# -*- coding: utf-8 -*-
"""22/ 状态机持久化（ota/state.json）—— 每一步幂等可重入。

为什么需要状态机（见调研 §2.4）：升级是多步、可能中途断电/被杀的操作。
把「走到哪一步」落盘，重入时按状态决定「续做 / 拒绝 / 回干净状态」，
而不是靠内存进度 —— kill -9 也不卡半切换。

状态流转（阶段 2 离线，不含 DOWNLOAD）：
  IDLE
   -> PREPARED   prepare 完成：包已解到 staging、库已备份、当前版本已记录
   -> VERIFIED   verify 完成：验签 + 逐文件对账通过，包在 incoming
   -> DONE       activate 完成：current 已切换到新版本
  FAILED：任一步失败，保留现场（state 里带 error）
"""
import json
import os

STATUS_IDLE = "IDLE"
STATUS_PREPARED = "PREPARED"
STATUS_VERIFIED = "VERIFIED"
STATUS_DONE = "DONE"
STATUS_FAILED = "FAILED"


def atomic_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class State:
    def __init__(self, ota_dir: str):
        self.path = os.path.join(ota_dir, "state.json")

    def load(self) -> dict:
        if not os.path.isfile(self.path):
            return {"status": STATUS_IDLE}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {"status": STATUS_IDLE}
        except (ValueError, OSError):
            # 状态文件坏了不该让 status 全挂 —— 退 IDLE（宁可重做，不卡死）
            return {"status": STATUS_IDLE}

    def save(self, d: dict) -> None:
        atomic_write(self.path,
                     json.dumps(d, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
