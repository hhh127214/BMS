# -*- coding: utf-8 -*-
"""人为制造背景 CPU 负载，用来复现「全量构建时 18/ 那条 SLA 变红」。

为什么需要它
------------
清单 D3 记录：18/ 步 38 在全量构建（机器忙）时 PASS=90，空闲时 PASS=91。
但在**空闲机器**上反复单跑永远复现不出来 —— 于是这条缺陷只能靠
"下次全量又红了"来被动确认，无法主动验证修没修好。

这里把「机器忙」变成**可控变量**：起 N 个纯 CPU 忙等进程，
让基准在与全量构建相近的负载下跑，从而**按需复现**。

★ 关键取舍：用忙等（busy loop）而不是算圆周率这类真计算。
  目的是占用 CPU 时间片、制造**调度竞争**，不引入额外的内存带宽/
  磁盘 IO 压力 —— 后者会改变被测代码的性质（缓存、缺页），
  那就不是在复现"构建时的负载"，而是在制造另一种噪声。

用法
----
    python 18/scripts/load_gen.py --procs 6 --hold-sec 60
"""
import argparse
import multiprocessing as mp
import os
import sys
import time


def _spin(deadline):
    """纯 CPU 忙等直到 deadline（墙钟秒）。不分配内存、不碰 IO。"""
    x = 0.0
    while time.time() < deadline:
        # 小循环：既占住 CPU，又让出检查点的开销可忽略
        for _ in range(1000):
            x += 1.0
    return x


def main():
    ap = argparse.ArgumentParser(description='制造背景 CPU 负载')
    ap.add_argument('--procs', type=int, default=6, help='忙等进程数')
    ap.add_argument('--hold-sec', type=float, default=60.0, help='持续秒数')
    ap.add_argument('--cpu-count', action='store_true', help='只打印 CPU 核数后退出')
    a = ap.parse_args()

    ncpu = os.cpu_count() or 1
    if a.cpu_count:
        print(ncpu)
        return 0
    print('cpu_count=%d  load_procs=%d  hold=%.1fs' % (ncpu, a.procs, a.hold_sec))
    print('LOAD_ON=1', flush=True)

    deadline = time.time() + a.hold_sec
    procs = []
    for _ in range(a.procs):
        p = mp.Process(target=_spin, args=(deadline,))
        p.daemon = True
        p.start()
        procs.append(p)
    for p in procs:
        p.join()
    return 0


if __name__ == '__main__':
    sys.exit(main())
