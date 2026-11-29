# -*- coding: utf-8 -*-
"""14/ — 辅助系统点表（17/ 选配模块 mod_*.json 的点表定义层接入）

为什么只有「点表定义」、没有「运行值」：
  辅助点（消防/温控/安防/开关，26 点）的**实时值**由 17/ 模拟器经 PointSink
  发布到 RT_DB 共享内存（17/src/aux_sim.h）。平台是纯 Python，读 RT_DB 需要
  跨进程桥接 —— 这与 C1「平台→07 下发」卡的是**同一条架构决策**（现场有
  P3 网关、EXT 唯一写者是网关，平台不能直接碰共享内存）。
  所以在桥接落地前，本模块只把**点表定义**（点名/类型/单位/默认值/范围）
  读进平台库，运行值如实标注「待桥接」，不伪造「有值」。

点表定义来源（都是仓库里 git 跟踪的 JSON，不是运行时产物）：
  17/data/mod_fire.json    消防 14 点
  17/data/mod_hvac.json    温控 7 点
  17/data/mod_sec.json     安防 2 点
  17/data/mod_switch.json  开关 3 点
"""

from __future__ import annotations

import json
import os
from typing import Optional

import emsdb

# 17/ 模块根（本文件在 14/src/ 下，仓库根再上一级进 17/data）
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
_AUX_DIR = os.path.join(_REPO_ROOT, "17", "data")

AUX_MODULES = ("fire", "hvac", "sec", "switch")


def _load_module_points(name: str) -> list[dict]:
    p = os.path.join(_AUX_DIR, f"mod_{name}.json")
    if not os.path.isfile(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (ValueError, OSError):
        return []
    pts = d.get("points", []) if isinstance(d, dict) else []
    return [x for x in pts if isinstance(x, dict) and x.get("name")]


def import_aux_points(conn) -> dict:
    """把 26 个辅助点的点表定义读进 aux_point 表（幂等，name 主键）。

    ★ 只读 17/data 的 JSON、只写定义层；运行值不碰（见模块 docstring）。
    """
    rows = []
    for mod in AUX_MODULES:
        for p in _load_module_points(mod):
            rng = p.get("range") or [0, 0]
            lo = float(rng[0]) if len(rng) >= 1 else 0.0
            hi = float(rng[1]) if len(rng) >= 2 else 0.0
            rows.append((
                str(p["name"]), mod, str(p.get("zone", "")),
                str(p.get("type", "digital")), str(p.get("unit", "")),
                lo, hi, float(p.get("default", 0)),
                "",  # note 留空，未来可补「器件级说明」
            ))
    conn.executemany(
        "INSERT OR REPLACE INTO aux_point(name, device, zone, ptype, unit,"
        " lo, hi, def_val, note) VALUES(?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return {"modules": list(AUX_MODULES), "rows": len(rows)}


def list_aux_points(conn) -> list[dict]:
    return emsdb.query(
        conn, "SELECT * FROM aux_point ORDER BY device, name")
