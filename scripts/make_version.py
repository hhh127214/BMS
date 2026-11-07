# -*- coding: utf-8 -*-
"""生成 <repo>/VERSION —— 远程 OTA 阶段 1 的版本号。

内容（JSON，sort_keys 稳定排序，跨平台一致）：
    schema      本文件结构版本，恒 1
    git_commit  构建时的 git HEAD（40 位小写 hex）
    build_time  构建时间（ISO 8601 带时区）
    files       关键产物 sha256 清单（相对仓库根的正斜杠路径 -> hex）

「关键产物」范围 —— 阶段 1 定位是「粗粒度内容指纹」，**不是**阶段 2 的逐文件 MANIFEST：
    - 14/schema.sql           数据库 schema（OTA 迁移要跟版本代码一致的「代码」）
    - 14/src/*.py             平台层源码（Python 直跑，源码即产物）
    - 15/*.html + 15/assets/*.{js,css}   前端静态文件（排除 15/tests/，测试非运行时产物）
不含 data/、logs/、output/、*.exe、*.o、*.csv、*.log 等数据与编译产物；
不含 C++ 模块（01~21/P1~P3）源码与二进制 —— 那部分由 git_commit 兜底，阶段 2 逐文件覆盖。

为什么只哈希确定性文件、不哈希 exe：exe 内容随重新编译而变化（链接时间戳等），
非确定性，做指纹会误报；阶段 2 校验的是「包内文件与打包时是否一致」，不涉及重编译。

为什么 VERSION 是「代码一部分、不进 shared/」：它描述的是**这一版代码**的身份，
必须跟着 release 目录走；数据外置的 shared/ 是跨版本复用的，放进去就错了（见阶段 0）。

用法：
    python scripts/make_version.py            # 生成 <repo>/VERSION
    python scripts/make_version.py --json     # 只把 VERSION JSON 打到 stdout，不落盘
"""
import argparse
import datetime
import glob
import hashlib
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_PATH = os.path.join(ROOT, "VERSION")

# 关键产物：确定性、跟 release 走的源码/静态文件（相对仓库根）。
# 15/ 只收「运行时前端」（根 index.html + assets/*），**排除 tests/**（测试辅助非运行时产物）。
KEY_PATTERNS = [
    os.path.join("14", "schema.sql"),
    os.path.join("14", "src", "*.py"),
    os.path.join("15", "*.html"),
    os.path.join("15", "assets", "*.js"),
    os.path.join("15", "assets", "*.css"),
]


def _git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


def collect_files() -> dict:
    """返回 {相对路径(正斜杠): 绝对路径}，去重。"""
    seen = {}
    for pat in KEY_PATTERNS:
        for p in glob.glob(os.path.join(ROOT, pat), recursive=True):
            if not os.path.isfile(p):
                continue
            rel = os.path.relpath(p, ROOT).replace(os.sep, "/")
            seen[rel] = p
    return seen


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_version():
    r = _git("rev-parse", "HEAD")
    commit = r.stdout.strip()
    if r.returncode != 0 or len(commit) != 40:
        sys.stderr.write("[FAIL] 取 git HEAD 失败（rc=%d）：%s\n"
                         % (r.returncode, r.stderr.strip()))
        return None
    files = {rel: sha256_of(abs_) for rel, abs_ in sorted(collect_files().items())}
    return {
        "schema": 1,
        "git_commit": commit,
        "build_time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": files,
    }


def main():
    ap = argparse.ArgumentParser(description="生成 VERSION（OTA 阶段 1 版本号）")
    ap.add_argument("--json", action="store_true", help="只打印 VERSION JSON，不落盘")
    a = ap.parse_args()

    v = build_version()
    if v is None:
        return 1
    text = json.dumps(v, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if a.json:
        sys.stdout.write(text)
        return 0
    with open(VERSION_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    print("[OK] VERSION 已生成：%s（关键文件 %d 个，commit=%s）"
          % (VERSION_PATH, len(v["files"]), v["git_commit"][:12]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
