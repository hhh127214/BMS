# -*- coding: utf-8 -*-
"""22/ 升级包清单（MANIFEST.json）—— 逐文件 sha256 对账。

为什么「逐文件」而不是整包一个哈希（见调研 §2.3）：
  1. 弱网分块续传要能边下边校验；
  2. 解开后做落盘自证，校验的是文件内容本身；
  3. 包里少一个文件，整包哈希发现不了，逐文件清单能。

MANIFEST.json 结构：
  {
    "schema": 1,
    "version": "v1.16.0",            # 本包版本
    "from_version": "v1.15.0",       # 升级前提版本（空 = 不限制）
    "files": {"xx.py": "<sha256>", ...}   # 相对 payload 根的路径 -> hex
  }
"""
import hashlib
import json
import os


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_files(base: str) -> dict:
    """收集 base 下所有常规文件，返回 {相对路径(正斜杠): 绝对路径}。"""
    out = {}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, base).replace(os.sep, "/")
            out[rel] = p
    return out


def build_manifest(payload_dir: str, version: str, from_version: str = "") -> dict:
    files = {rel: sha256_file(abs_) for rel, abs_ in collect_files(payload_dir).items()}
    return {
        "schema": 1,
        "version": version,
        "from_version": from_version,
        "files": files,
    }


def load_manifest(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def manifest_text(m: dict) -> str:
    """签名/比对用的规范化文本（键排序 + 结尾换行）。"""
    return json.dumps(m, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def verify_manifest(m: dict, payload_dir: str) -> list[str]:
    """逐文件对账 payload_dir 与 MANIFEST.files，返回问题列表（空 = 一致）。

    对账是**双向**的：包内多出未记录的文件、MANIFEST 有但包内缺失，都算问题。
    """
    problems = []
    if m.get("schema") != 1:
        problems.append("schema 字段缺失或不为 1")
    files = m.get("files", {})
    if not isinstance(files, dict) or not files:
        problems.append("files 清单为空")
        return problems
    actual = collect_files(payload_dir)
    for rel in sorted(set(files) | set(actual)):
        if rel not in files:
            problems.append("%s  包内有但 MANIFEST 未记录" % rel)
            continue
        if rel not in actual:
            problems.append("%s  MANIFEST 有但包内缺失" % rel)
            continue
        got = sha256_file(actual[rel])
        if got != files[rel]:
            problems.append("%s  哈希不符" % rel)
    return problems
