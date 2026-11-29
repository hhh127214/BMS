#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PDF → 点表的**会话层**（14/ 平台侧，零三方依赖）

为什么要有这一层：
  `tools/pdf2meter/` 是 PC 侧离线命令行工具；平台界面要把它包装成"选文件 → 抽取
  → 质检 → 改映射 → 出模板 → 入库"的连续操作。两者之间需要一个**会话**：
  PDF 上传后要留住文件、抽取结果要留住 JSON、32 行映射要能续改。

  ★ 14/ 继续保持零三方依赖：PyMuPDF 只在子进程 `tools/pdf2meter/extract.py` 里用。
    现场机若没装 pymupdf，报的是明确文案，而不是 14/ 启动时就 ImportError。
  ★ 会话目录走 `emsdb.data_dir()`，跟随 EMS_DATA_DIR 外置，OTA 换代码不丢数据。
  ★ 文件名只取 basename、会话号只允许十六进制；不许用前端给的路径拼文件。
"""

from __future__ import annotations

import base64
import binascii
import csv
import datetime
import io
import json
import os
import re
import subprocess
import sys
import time
import uuid
from typing import Any, Optional

import emsdb
import metertpl
import pointmap

SESSION_RE = re.compile(r"^[0-9a-f]{24}$")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024       # 25 MB：厂家手册够用，避免内存打满
SESSION_TTL_S = 24 * 3600                 # 一天未动即清理
TOOL_TIMEOUT_S = 180

# 本文件在 <root>/14/src/pdf2meter.py；工具在 <root>/tools/pdf2meter/
MODULE_ROOT = os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))
TOOLS_DIR = os.path.join(MODULE_ROOT, "tools", "pdf2meter")

# make_template.py 的映射表列（与它自己的 SKELETON_COLS 同源；这里只读不写死校验，
# 列齐不齐交给子进程报错，避免两处契约漂移）
MAPPING_COLS = [
    "idx", "name", "table", "encoding", "word_order", "scale", "writable",
    "unit", "addr", "note", "src", "cand_name", "cand_addr", "cand_table",
    "checked",
]


class P2MError(Exception):
    """可预期的用户输入/工具失败（不是平台内部炸了）。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def session_dir() -> str:
    d = os.path.join(emsdb.data_dir(), "pdf2meter_sessions")
    os.makedirs(d, exist_ok=True)
    return d


def _python() -> str:
    """优先环境变量指定的解释器（现场机可用离线 venv），否则用当前解释器。"""
    return os.environ.get("EMS_PDF2METER_PYTHON") or sys.executable


def purge_expired(now: Optional[float] = None) -> int:
    """清理过期会话。返回删掉的会话数；失败留目录不假装成功。"""
    now = time.time() if now is None else now
    root = session_dir()
    n = 0
    for name in os.listdir(root):
        d = os.path.join(root, name)
        if not SESSION_RE.match(name) or not os.path.isdir(d):
            continue
        meta_path = os.path.join(d, "session.json")
        try:
            meta = json.load(io.open(meta_path, encoding="utf-8"))
            stamp = float(meta.get("updated_at") or meta.get("created_at") or 0)
        except (OSError, ValueError, TypeError):
            stamp = 0.0
        if stamp and now - stamp <= SESSION_TTL_S:
            continue
        try:
            for f in os.listdir(d):
                p = os.path.join(d, f)
                if os.path.isfile(p):
                    os.remove(p)
            os.rmdir(d)
            n += 1
        except OSError:
            pass
    return n


def _session_path(sid: str) -> str:
    if not SESSION_RE.match(str(sid or "")):
        raise P2MError("会话号格式不正确（应为 24 位十六进制）")
    d = os.path.join(session_dir(), str(sid))
    if not os.path.isdir(d):
        raise P2MError("会话不存在或已过期，请重新上传 PDF", 404)
    return d


def _load(sid: str) -> dict:
    d = _session_path(sid)
    p = os.path.join(d, "session.json")
    try:
        meta = json.load(io.open(p, encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise P2MError(f"会话元数据损坏：{e}", 500)
    meta["_dir"] = d
    return meta


def _save(sid: str, meta: dict) -> None:
    d = _session_path(sid)
    meta["updated_at"] = time.time()
    tmp = os.path.join(d, "session.json.tmp")
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.replace(tmp, os.path.join(d, "session.json"))


def _clean_name(name: str) -> str:
    base = os.path.basename(str(name or "")).replace("\\", "/").split("/")[-1]
    base = base.strip()
    if not base or base in (".", "..") or len(base) > 160:
        raise P2MError("PDF 文件名不合法")
    if not base.lower().endswith(".pdf"):
        raise P2MError("只接受 .pdf 文件")
    return base


def create_session(name: str, b64: str, pages: str = "",
                   password: str = "") -> dict:
    """上传：base64 → 会话目录/input.pdf。不做任何"猜文件类型"。"""
    purge_expired()
    fname = _clean_name(name)
    try:
        raw = base64.b64decode(str(b64 or ""), validate=True)
    except (binascii.Error, ValueError):
        raise P2MError("文件内容不是合法的 base64")
    if not raw:
        raise P2MError("PDF 文件为空")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise P2MError(f"PDF 超过 {MAX_UPLOAD_BYTES // 1024 // 1024} MB 上限")
    if not raw.lstrip()[:5] == b"%PDF-":
        raise P2MError("文件头不是 %PDF-，请确认选的是 PDF 而不是扫描图片或改名文件")

    sid = uuid.uuid4().hex[:24]
    d = os.path.join(session_dir(), sid)
    os.makedirs(d, exist_ok=False)
    with open(os.path.join(d, "input.pdf"), "wb") as f:
        f.write(raw)
    meta = {
        "session_id": sid,
        "filename": fname,
        "bytes": len(raw),
        "pages": str(pages or "")[:80],
        "password_set": bool(password),
        # 只在本地会话里暂存、绝不回传给前端；带口令的 PDF 才能抽。
        "password": str(password or "")[:200],
        "created_at": time.time(),
        "updated_at": time.time(),
        "state": "uploaded",
    }
    _save(sid, meta)
    return {"session_id": sid, "filename": fname, "bytes": len(raw),
            "state": "uploaded"}


def get_session(sid: str) -> dict:
    purge_expired()
    m = _load(sid)
    return {k: v for k, v in m.items() if k not in ("_dir", "password")}


def _run(script: str, args: list[str]) -> tuple[int, str, str]:
    """在 tools/pdf2meter 目录里跑一个离线脚本。rc=1 由调用方判定是否可接受。"""
    exe = _python()
    path = os.path.join(TOOLS_DIR, script)
    if not os.path.isfile(path):
        raise P2MError(f"缺少工具 {script}（应位于 tools/pdf2meter/）", 500)
    try:
        r = subprocess.run([exe, path] + args, cwd=TOOLS_DIR,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=TOOL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise P2MError(f"{script} 超时（{TOOL_TIMEOUT_S}s），可能是手册页数过多", 504)
    except OSError as e:
        raise P2MError(f"无法启动 {script}：{e}。检查 EMS_PDF2METER_PYTHON 是否装了 pymupdf", 500)
    return r.returncode, r.stdout or "", r.stderr or ""


def _regs_path(d: str) -> str:
    return os.path.join(d, "regs.json")


def _need_regs(meta: dict) -> str:
    p = _regs_path(meta["_dir"])
    if not os.path.isfile(p):
        raise P2MError("还没抽取，请先点「开始抽取」", 409)
    return p


def extract(sid: str) -> dict:
    """抽取：写 regs.json，返回清单与统计。重复抽取会覆盖，不累计。"""
    m = _load(sid)
    d = m["_dir"]
    pdf = os.path.join(d, "input.pdf")
    if not os.path.isfile(pdf):
        raise P2MError("会话里没有 PDF，请重新上传", 409)
    args = ["--pdf", pdf, "--out", _regs_path(d)]
    if m.get("pages"):
        args += ["--pages", m["pages"]]
    if m.get("password"):
        args += ["--password", m["password"]]
    rc, out, err = _run("extract.py", args)
    if rc != 0:
        tail = (err or out).strip().splitlines()[-6:]
        raise P2MError("PDF 抽取失败：" + "；".join(tail)[:500], 500)
    try:
        data = json.load(io.open(_regs_path(d), encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise P2MError(f"抽取结果无法读取：{e}", 500)
    rows = data.get("registers") or []
    src = data.get("source") or {}
    skipped = src.get("pages_skipped") or []
    summary = {
        "session_id": sid,
        "vendor": (data.get("identity") or {}).get("vendor") or "",
        "model": (data.get("identity") or {}).get("model") or "",
        "rows": len(rows),
        "pages_scanned": len(src.get("pages_scanned") or []),
        "pages_no_text": len(src.get("pages_without_text") or []),
        "skipped": [{"page": x.get("page"), "why": x.get("why")} for x in skipped],
        "unsupported_encoding": sum(1 for r in rows
                                    if not r.get("encoding_supported", True)),
        "registers": rows,
        "log": out.strip().splitlines()[-12:],
    }
    m["state"] = "extracted"
    _save(sid, m)
    return summary


def qc(sid: str) -> dict:
    """质检：qc.py 的 rc=1 表示"有 SUSPECT 交人工"，不是程序失败。"""
    m = _load(sid)
    regs = _need_regs(m)
    report = os.path.join(m["_dir"], "qc.txt")
    rc, out, err = _run("qc.py", ["--in", regs, "--show", "0", "--out", report])
    if rc >= 2 or err.strip():
        raise P2MError("质检工具失败：" + (err or out).strip()[:400], 500)
    mo = re.search(r"PASS=(\d+)\s+SUSPECT=(\d+)", out)
    return {
        "session_id": sid,
        "pass": int(mo.group(1)) if mo else 0,
        "suspect": int(mo.group(2)) if mo else 0,
        "needs_review": rc == 1,
        "report": out.strip()[:20000],
    }


def skeleton(sid: str) -> dict:
    """生成 32 行映射骨架；cand_* 是提示，checked 一律留空等人确认。"""
    m = _load(sid)
    regs = _need_regs(m)
    d = m["_dir"]
    path = os.path.join(d, "mapping.csv")
    rc, out, err = _run("make_template.py",
                        ["--regs", regs, "--skeleton", path])
    if rc != 0:
        tail = (err or out).strip().splitlines()[-6:]
        raise P2MError("生成映射骨架失败：" + "；".join(tail)[:500], 500)
    with io.open(path, "r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    mo = re.search(r"猜到候选\s*(\d+)\s*行", out)
    m["state"] = "mapping"
    _save(sid, m)
    return {"session_id": sid, "rows": rows[:32],
            "candidates": int(mo.group(1)) if mo else 0,
            "log": out.strip().splitlines()[-6:]}


def _points_from_rows(rows: Any, role: str) -> list[dict]:
    if not isinstance(rows, list) or len(rows) != 32:
        raise P2MError("映射表必须固定 32 行（行序即索引），不能增删或换序")
    baseline = pointmap.normalize(pointmap.read_baseline())
    sparse = role != metertpl.ROLE_STATION
    pts: list[dict] = []
    for i, (r, b) in enumerate(zip(rows, baseline)):
        if not isinstance(r, dict):
            raise P2MError(f"第 {i + 1} 行格式不对")
        name = str(r.get("name") or "").strip()
        if name != b["name"]:
            raise P2MError(f"第 {i + 1} 行点名应为 {b['name']}，实际「{name}」")
        yes = str(r.get("checked") or "").strip().lower() in ("yes", "y", "1", "true")
        addr = str(r.get("addr") or "").strip()
        if sparse and not yes:
            continue                      # 稀疏档：未勾选的点不进模板，不补 0
        if not yes:
            raise P2MError(f"第 {i + 1} 行 {name} 未勾选确认（checked≠yes）")
        if not addr:
            raise P2MError(f"第 {i + 1} 行 {name} 的地址为空；0 是合法 Modbus 地址，不能拿来充数")
        p = {
            "name": name,
            "table": str(r.get("table") or "").strip(),
            "address": addr,
            "encoding": str(r.get("encoding") or "").strip(),
            "word_order": str(r.get("word_order") or "high").strip(),
            "scale": str(r.get("scale") or "0").strip(),
            "writable": str(r.get("writable") or "ro").strip(),
            "unit": str(r.get("unit") or "").strip(),
            "note": str(r.get("note") or "")[:200],
        }
        if sparse:
            p["idx"] = int(r.get("idx") if r.get("idx") is not None else i)
        pts.append(p)
    if not pts:
        raise P2MError("一行都没勾选；稀疏档至少要确认一个点")
    return pts


def build_template(sid: str, body: dict) -> dict:
    """出模板：用 14/src 自己的 metertpl 校验（与建台同一套判据）。"""
    m = _load(sid)
    role = str(body.get("role") or metertpl.ROLE_STATION).lower()
    meta = {
        "vendor": str(body.get("vendor") or "").strip(),
        "model": str(body.get("model") or "").strip(),
        "meter_type": str(body.get("meter_type") or "").strip(),
        "role": role,
        "protocol": "modbus_tcp",
        "default_port": body.get("default_port", 502),
        "default_unit": body.get("default_unit", 1),
        "source": f"PDF: {m.get('filename', '')} (session {sid})",
        "note": str(body.get("note") or "")[:500],
    }
    if body.get("template_id"):
        meta["template_id"] = str(body["template_id"]).strip()
    try:
        tpl = metertpl.validate_meta(meta)
        pts = metertpl.validate_points(_points_from_rows(body.get("rows"), role), role)
    except metertpl.MeterTplError as e:
        raise ApiLikeError(e.message, e.status)
    tpl["points"] = pts
    out = os.path.join(m["_dir"], "template.json")
    with io.open(out, "w", encoding="utf-8") as f:
        json.dump(tpl, f, ensure_ascii=False, indent=2)
    m["state"] = "template"
    _save(sid, m)
    return {
        "session_id": sid,
        "template": tpl,
        "csv_text": pointmap.to_csv_text(pts, {"source": meta["source"]}),
    }


class ApiLikeError(P2MError):
    """继承 P2MError，只是把 metertpl 的 status 带过来（不改行为）。"""


def discard(sid: str) -> dict:
    d = _session_path(sid)
    for f in os.listdir(d):
        p = os.path.join(d, f)
        if os.path.isfile(p):
            os.remove(p)
    os.rmdir(d)
    return {"ok": True, "session_id": sid}
