# -*- coding: utf-8 -*-
"""22/ 阶段 5：升级任务（灰度白名单 + 审批窗口）+ 校验 + 签发权限。

任务 = 一份 JSON（`ota-task.json`）：
  {
    "schema": 1,
    "version": "v2",
    "allow_stations": ["station-01", "station-03"],   // 灰度白名单（站号）
    "window_start": "2026-11-01T00:00:00",            // 审批窗口起止（可空 = 不限）
    "window_end":   "2026-11-02T00:00:00"
  }

装置侧 `activate` 前校验任务：自己在白名单、时间在窗口内，否则拒绝（阶段 5 验收 ①④）。
签发工具 `issue` 带 `--role`：非 admin 拒绝（403 语义，阶段 5 验收 ③）。
审计记录在 `ota/audit.log`（append 文本），`audit export` 导出为 CSV 举证（阶段 5 验收 ②）。
"""
import csv
import datetime
import json
import os


def load_task(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _parse_dt(s):
    if not s:
        return None
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)  # 统一 naive（窗口按本地时间语义）
    return dt


def check_task(task: dict, station_id: str, now=None) -> list[str]:
    """校验任务是否允许本装置此刻升级。返回问题列表（空 = 通过）。

    ★ now 与窗口都按 naive（本地时间）比较 —— 阶段 5 的窗口是「本地审批窗口」语义，
      不跨时区，naive 一致即可（避免 aware/naive 混比报 TypeError）。
    """
    if now is None:
        now = datetime.datetime.now()
    problems = []
    allow = task.get("allow_stations") or []
    if allow and station_id not in allow:
        problems.append("站号 %s 不在灰度白名单 %s" % (station_id, allow))
    ws = _parse_dt(task.get("window_start"))
    we = _parse_dt(task.get("window_end"))
    if ws is not None and now < ws:
        problems.append("未到审批窗口（%s）" % task.get("window_start"))
    if we is not None and now > we:
        problems.append("已过审批窗口（%s）" % task.get("window_end"))
    return problems


def issue_task(role: str, version: str, allow_stations, window_start="",
               window_end="") -> dict:
    """签发升级任务。非 admin 拒绝（403 语义）。"""
    if (role or "").strip().lower() != "admin":
        raise PermissionError("403：仅 admin 可签发升级任务（当前 role=%s）" % role)
    return {
        "schema": 1,
        "version": version,
        "allow_stations": list(allow_stations),
        "window_start": window_start,
        "window_end": window_end,
    }


def export_audit(audit_log_path: str, out_csv: str) -> int:
    """把 ota/audit.log 导出为 CSV（举证用）。返回导出条数。"""
    rows = []
    if os.path.isfile(audit_log_path):
        with open(audit_log_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line.strip():
                    continue
                # 格式：<ts>  <action>  <detail>（两个空格分隔三段）
                parts = line.split("  ", 2)
                ts = parts[0] if len(parts) > 0 else ""
                action = parts[1] if len(parts) > 1 else ""
                detail = parts[2] if len(parts) > 2 else ""
                rows.append((ts, action, detail))
    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    with open(out_csv, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "action", "detail"])
        w.writerows(rows)
    return len(rows)
