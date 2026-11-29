# -*- coding: utf-8 -*-
"""14/ — OTA 状态只读视图（接入 22/ 离线升级器，不改其状态机）

为什么是「只读挂载」而不是「平台驱动升级」：
  22/ 的升级器是独立 CLI，状态机（ota/state.json）+ current 指针 + releases/
  都由它维护，且它是**离线、零网络**的合规形态（27 号令第十五条：装置不能
  主动出网拉包）。平台这里只做一件事——把「当前版本 / 升级状态 / 可用版本」
  读出来给运维看，**不写、不触发、不改**任何升级动作。

数据来源（都是只读文件）：
  · VERSION          由 scripts/make_version.py 生成（git_commit + build_time + 关键产物 sha256）
  · ota/state.json   22/src/state.py 维护（IDLE/PREPARED/VERIFIED/DONE/FAILED）
  · current          22/src/switcher.py 维护（软链或指针文件，内容 = 版本目录名）

部署根（EMS_OTA_ROOT）：
  · 未设 → 探测仓库根（开发态），读 <repo>/VERSION；state/current 大概率不存在，
    如实报「未部署」。
  · 已设 → 读 <EMS_OTA_ROOT>/VERSION、<EMS_OTA_ROOT>/ota/state.json、
    <EMS_OTA_ROOT>/current。
  与 EMS_DATA_DIR 同一纪律：函数级读 env，不模块级缓存。
"""

from __future__ import annotations

import json
import os
from typing import Optional

import emsdb

# 部署根默认探测：<repo>（22/ 的 --root 在开发态就是仓库根）
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def ota_root() -> str:
    """OTA 安装根。设 EMS_OTA_ROOT 则用它；否则退仓库根（开发态）。"""
    return os.environ.get("EMS_OTA_ROOT") or _REPO_ROOT


def _read_version(root: str) -> Optional[dict]:
    p = os.path.join(root, "VERSION")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (ValueError, OSError):
        return None


def _read_state(root: str) -> Optional[dict]:
    p = os.path.join(root, "ota", "state.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (ValueError, OSError):
        return None


def _read_current(root: str) -> Optional[str]:
    p = os.path.join(root, "current")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            s = f.read().strip()
        return s or None
    except OSError:
        return None


def read_status() -> dict:
    """读 OTA 状态（只读）。返回结构化 dict，前端系统自检页直接摊平展示。

    ★ 三个来源各自独立降级：任一文件不存在 / 损坏，对应字段 = null，
      整体不报错、不伪造「已部署」。这与「未采集字段显式显示缺失」同一纪律。
    """
    root = ota_root()
    ver = _read_version(root)
    state = _read_state(root)
    cur = _read_current(root)

    return {
        "deployed": bool(ver or state or cur),
        "ota_root": root,
        "version": {
            "git_commit": (ver or {}).get("git_commit"),
            "build_time": (ver or {}).get("build_time"),
            "schema": (ver or {}).get("schema"),
            "file_count": len((ver or {}).get("files", {})) or None,
        },
        "upgrade_state": (state or {}).get("status"),
        "upgrade_error": (state or {}).get("error"),
        "current_version": cur,
        # 已落盘的可用版本目录（releases/ 下），只读列出
        "available_versions": _list_versions(root),
    }


def _list_versions(root: str) -> list[str]:
    """releases/ 下已存在的版本目录（只读列出，不排序语义）。"""
    rel = os.path.join(root, "releases")
    if not os.path.isdir(rel):
        return []
    try:
        return sorted(
            n for n in os.listdir(rel)
            if os.path.isdir(os.path.join(rel, n))
        )
    except OSError:
        return []
