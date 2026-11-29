# -*- coding: utf-8 -*-
"""14/ — 进程健康只读视图（读 19/ supervisor 落的 procs.json）

数据来源：19/src/ems_supervisor.py 在主循环里节流（每 1 s）原子写
  <log_dir>/procs.json（log_dir 默认 <root>/log）。平台只读挂载，
  不碰守护器的拉起/回收逻辑。

部署根复用 otastatus.ota_root() 的探测（EMS_OTA_ROOT → 仓库根），
  因为 supervisor 的 --root 与 OTA 的 --root 是**同一个安装根**（/opt/ems）。

★ 空态纪律：procs.json 不存在 = 守护器没在跑 / 没部署，如实报
  supervising=false + procs=[]，不伪造「4 个进程都在跑」。
"""

from __future__ import annotations

import json
import os
from typing import Optional

import otastatus


def _read_procs() -> Optional[dict]:
    """读 <root>/log/procs.json（可能被 log_dir 覆盖，先按默认路径读）。"""
    root = otastatus.ota_root()
    for rel in ("log/procs.json", "procs.json"):
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                return d if isinstance(d, dict) else None
            except (ValueError, OSError):
                return None
    return None


def read_health() -> dict:
    """进程健康只读视图。结构对齐 procs.json，缺文件时给空态。"""
    d = _read_procs()
    if d is None:
        return {"supervising": False, "procs": [], "stale": True}
    # 状态文件可能因守护器刚停 / 卡死而滞留：加一个陈旧判定。
    # procs.json 含 ts_wall（墙钟秒），若超过 10 s 没更新，判 stale。
    try:
        age = __import__("time").time() - float(d.get("ts_wall", 0))
        d["stale"] = age > 10.0
    except (TypeError, ValueError):
        d["stale"] = True
    return d
