# -*- coding: utf-8 -*-
"""跑全量构建：以 cmd 调起 scripts\\build_all.bat，日志落 build_all.log。

只设 EMS_NODE（钉死 Node 运行时）；**刻意不设 EMS_PYTHON** ——
设了会顶掉 13/ 对自己 .venv 的探测，跨语言层静默跳过、基线少 78。

★ EMS_NODE 的路径（G3，2026-10-30 修）：原先硬编码成某个用户个人目录
  （C:/Users/31857/.../node.exe），换台机器必 assert 失败 —— 而这个脚本是
  给任何人跑全量用的。**改成环境探测**：优先用 EMS_NODE 环境变量，
  没有就找 managed node，再退化到 PATH 里的 node；都找不到才报错。
  报错信息要明确说"该怎么办"，不能只留一个 assert 让人猜。
"""
import glob
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, 'build_all.log')
BAT = os.path.join(ROOT, 'scripts', 'build_all.bat')


def _find_node():
    """按优先级找 node.exe：环境变量 → managed 运行时 → PATH。

    为什么优先 managed：全 club 的构建脚本约定一致的 Node 版本。
    版本号取最新的一份（本机实测 22.22.2-3）。
    """
    cand = os.environ.get('EMS_NODE')
    if cand and os.path.exists(cand):
        return cand, '环境变量 EMS_NODE'
    home = os.path.expanduser('~')
    pats = [os.path.join(home, '.workbuddy', 'binaries', 'node', 'versions', '*', 'node.exe')]
    hits = []
    for pat in pats:
        hits.extend(glob.glob(pat))
    # Windows 上 managed node 可能只有 node.exe 没有 npm，判存在即可
    if hits:
        hits.sort()
        return hits[-1], 'managed node'
    which = shutil.which('node')
    if which:
        return which, 'PATH 里的 node'
    return None, ''


def main():
    node, why = _find_node()
    if not node:
        print('[FAIL] 找不到 node.exe：前端自检（15/）需要它。'
              '请设环境变量 EMS_NODE 指向 node.exe，或安装 managed node。')
        return 1
    assert os.path.exists(BAT), BAT

    env = dict(os.environ)
    env.pop('EMS_PYTHON', None)
    env['EMS_NODE'] = node

    print('EMS_NODE = %s  （来源：%s）' % (node, why))
    if 'MinGW' not in os.environ.get('PATH', ''):
        print('[提示] PATH 里没看到 MinGW：若后面 C++ 步骤报找不到 g++，'
              '先把它加进 PATH 再跑')

    t0 = time.time()
    # ★ 用**相对路径**调起：根目录含括号 `(cn)`，cmd 会把绝对路径里的括号当分组符号，
    #   表现是 `'D:\wb' 不是内部或外部命令`。cwd 已经钉在 ROOT，相对路径一样准。
    with open(LOG, 'wb') as f:
        p = subprocess.run(['cmd', '/c', r'scripts\build_all.bat'], cwd=ROOT, env=env,
                           stdout=f, stderr=subprocess.STDOUT)
    dt = time.time() - t0
    print('BUILD_RC=%d  elapsed=%.1fs  log=%s' % (p.returncode, dt, LOG))
    return 0


sys.exit(main())
