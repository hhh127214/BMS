# -*- coding: utf-8 -*-
"""校验 <repo>/VERSION —— 远程 OTA 阶段 1 的版本自检（--selfcheck）。

做什么：
    1. 读 VERSION，校验 schema 与 git_commit 格式；
    2. 对 files 里每个关键产物重算 sha256，与 VERSION 记录对账；
    3. 任一文件缺失 / 哈希不符 / 结构问题 → 打印差异，退出非 0。

为什么叫 selfcheck 而不是「跟 git 对比」：现场部署侧**没有 git**、也不重新编译，
只能「重算已部署文件的哈希，与出包时记录的哈希对账」—— 这就是「验货」。
所以本脚本**零依赖**（标准库 + 文件系统），能在无 git 的现场跑。

用法：
    python scripts/check_version.py --selfcheck
"""
import argparse
import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_PATH = os.path.join(ROOT, "VERSION")

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description="VERSION 自检（--selfcheck）")
    ap.add_argument("--selfcheck", action="store_true",
                    help="对账 VERSION 里的关键产物哈希，任一不符退出非 0")
    a = ap.parse_args()
    if not a.selfcheck:
        ap.print_help()
        return 2

    if not os.path.isfile(VERSION_PATH):
        sys.stderr.write("[FAIL] 找不到 %s\n" % VERSION_PATH)
        return 1

    with open(VERSION_PATH, "r", encoding="utf-8") as f:
        try:
            v = json.load(f)
        except json.JSONDecodeError as e:
            sys.stderr.write("[FAIL] VERSION 不是合法 JSON：%s\n" % e)
            return 1

    problems = []
    if v.get("schema") != 1:
        problems.append("schema 字段缺失或不为 1")
    commit = v.get("git_commit", "")
    if not COMMIT_RE.match(commit):
        problems.append("git_commit 不是 40 位 hex：%r" % commit)

    files = v.get("files", {})
    if not isinstance(files, dict) or not files:
        problems.append("files 清单为空")

    bad = []
    for rel, want in sorted(files.items()):
        p = os.path.join(ROOT, *rel.split("/"))
        if not os.path.isfile(p):
            bad.append("%s  缺失" % rel)
            continue
        got = sha256_of(p)
        if got != want:
            bad.append("%s  哈希不符（记录 %s… 实际 %s…）"
                       % (rel, want[:12], got[:12]))

    if problems or bad:
        for m in problems:
            sys.stderr.write("[FAIL] %s\n" % m)
        for m in bad:
            sys.stderr.write("[FAIL] %s\n" % m)
        sys.stderr.write("[FAIL] selfcheck 未通过：%d 个结构问题，%d 个文件问题\n"
                         % (len(problems), len(bad)))
        return 1

    print("[OK] selfcheck 通过：git_commit=%s，关键文件 %d 个哈希全部一致"
          % (commit[:12], len(files)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
