# -*- coding: utf-8 -*-
"""22/ current 指针与版本目录 —— 离线升级的「切换」核心。

目录布局（部署侧，见调研 §2.1）：
  <root>/
    current -> releases/vX        （软链 or 指针文件，切换只动它）
    releases/vX/                  （各版本完整业务树）
    shared/                       （数据，OTA 永不碰）
    ota/{staging,incoming,state.json,pub.pem}

current 指针跨平台抽象：
  - Linux 生产：真软链（os.symlink）
  - Windows 测试：指针文件（current 内容 = 版本目录名）
  两者都走「tmp + os.replace」原子替换，语义一致；kill -9 也不留半切换态。

版本号比较：v1.16.0 -> (1,16,0)，用于降级防护（默认禁止降到更低版本）。
"""
import os
import re

CURRENT_NAME = "current"
RELEASES_DIR = "releases"


def parse_version(v):
    """'v1.16.0' / '1.16.0' -> (1,16,0)；解析不了返回 None。"""
    m = re.match(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?", (v or "").strip())
    if not m:
        return None
    return tuple(int(x) for x in m.groups() if x is not None)


def list_versions(root: str) -> list[str]:
    """releases/ 下的版本目录名（按版本号排序）。"""
    rd = os.path.join(root, RELEASES_DIR)
    if not os.path.isdir(rd):
        return []
    out = []
    for name in os.listdir(rd):
        if os.path.isdir(os.path.join(rd, name)):
            out.append(name)
    out.sort(key=lambda n: parse_version(n) or (0,))
    return out


class CurrentLink:
    """current 指针：软链（Linux）或文件（Windows），读 + 原子切换。"""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.path = os.path.join(self.root, CURRENT_NAME)

    def read(self):
        """返回 current 指向的版本目录名；不存在返回 None。"""
        if os.path.islink(self.path):
            target = os.readlink(self.path)
            return os.path.basename(target.rstrip("/\\"))
        if os.path.isfile(self.path):
            txt = open(self.path, "r", encoding="utf-8").read().strip()
            return txt or None
        return None

    def set(self, version: str) -> None:
        """把 current 原子切到 releases/<version>。

        ★ 原子语义：先写 tmp（软链 or 文件），再 os.replace。任何时刻 kill -9，
          current 要么是旧值、要么是新值，绝无半切换。残留 .tmp 由上层清理。
        """
        target = os.path.join(RELEASES_DIR, version)
        tmp = self.path + ".tmp"
        if os.path.islink(tmp) or os.path.isfile(tmp):
            os.remove(tmp)
        try:
            os.symlink(target, tmp)
            os.replace(tmp, self.path)
            return
        except (OSError, NotImplementedError):
            if os.path.islink(tmp) or os.path.isfile(tmp):
                os.remove(tmp)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(version + "\n")
        os.replace(tmp, self.path)


def cleanup_tmp(root: str) -> None:
    """清理 current 切换残留的 .tmp（kill -9 后重入时调用）。"""
    tmp = os.path.join(root, CURRENT_NAME + ".tmp")
    if os.path.islink(tmp) or os.path.isfile(tmp):
        os.remove(tmp)
