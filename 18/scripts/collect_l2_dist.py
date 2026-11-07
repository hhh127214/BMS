# -*- coding: utf-8 -*-
"""D1/D3 取证：连跑 N 轮 18/ 基准，收集每条 SLA 的实测值分布。

为什么不直接改阈值：把 2.0 调大到 3.0 也能"让红变绿"，但那是把判据的
区分度一起抹掉 —— 真退化（泄漏导致末段变慢）也会一起被放过。
先拿分布，看清「抖动」与「退化」在数值上到底能不能分开，再决定改什么。

输出：每行一轮的 JSON（sla 名 -> measured / ok），供后续统计。
"""
import argparse
import json
import multiprocessing as mp
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT18 = os.path.dirname(HERE)
EXE = os.path.join(ROOT18, 'build', 'test_perf_bench.exe')


def _spin(deadline):
    """纯 CPU 忙等（占时间片，不引入内存带宽/IO 噪声，见 load_gen.py 说明）。"""
    x = 0.0
    while time.time() < deadline:
        for _ in range(1000):
            x += 1.0
    return x


class LoadCtx(object):
    """背景 CPU 负载上下文：起 N 个忙等进程，退出时收干净。"""

    def __init__(self, procs, hold_sec):
        self.procs_n = procs
        self.deadline = time.time() + hold_sec
        self.ps = []

    def __enter__(self):
        if self.procs_n <= 0:
            return self
        for _ in range(self.procs_n):
            p = mp.Process(target=_spin, args=(self.deadline,))
            p.daemon = True
            p.start()
            self.ps.append(p)
        time.sleep(1.0)     # 等负载真正压上来再开始测
        return self

    def __exit__(self, *exc):
        for p in self.ps:
            if p.is_alive():
                p.terminate()
            p.join(timeout=5)
        return False

# 形如：
# [PASS] SLA-L2  性能不随运行时长退化（末段/头段 p99）  |  ratio ratio<= 2.0000 x  |  measured=0.9693 (den=16.3000)  | ...
LINE = re.compile(r'\[(?P<st>PASS|FAIL)\]\s+(?P<id>SLA-[A-Za-z0-9]+)\s+(?P<name>.*?)\s*\|\s*'
                  r'(?P<kind>\w+)\s+(?P<dir>[^|]*?)\s*\|\s*measured=(?P<val>-?[\d.]+)')
SUMMARY = re.compile(r'PASS=(\d+)\s+FAIL=(\d+)\s+SKIPPED=(\d+)')


def one_round():
    t0 = time.time()
    r = subprocess.run([EXE], capture_output=True, text=True, timeout=900)
    dt = time.time() - t0
    out = (r.stdout or '') + (r.stderr or '')
    slas = {}
    for m in LINE.finditer(out):
        slas[m.group('id')] = {
            'ok': m.group('st') == 'PASS',
            'measured': float(m.group('val')),
            'name': m.group('name').strip(),
        }
    summ = None
    m = SUMMARY.search(out)
    if m:
        summ = {'pass': int(m.group(1)), 'fail': int(m.group(2)),
                'skipped': int(m.group(3))}
    return {'rc': r.returncode, 'sec': round(dt, 1), 'slas': slas, 'summary': summ,
            'raw_tail': out[-400:]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--rounds', type=int, default=15)
    ap.add_argument('--out', default=os.path.join(ROOT18, 'build', 'l2_dist.jsonl'))
    ap.add_argument('--load', type=int, default=0,
                    help='背景忙等进程数（>0 即复现"全量构建时机器忙"）')
    ap.add_argument('--tag', default='idle', help='写进每条记录的场景标记')
    a = ap.parse_args()

    if not os.path.isfile(EXE):
        print('[FAIL] 缺少 %s' % EXE)
        return 1

    print('cpu_count=%s  load=%d  rounds=%d  tag=%s'
          % (os.cpu_count(), a.load, a.rounds, a.tag))
    # 负载要覆盖整个采集期：每轮按 40s 上限估，再加 30s 余量
    hold = a.rounds * 40.0 + 30.0

    rows = []
    with LoadCtx(a.load, hold):
        for i in range(1, a.rounds + 1):
            r = one_round()
            r['tag'] = a.tag
            rows.append(r)
            l2 = r['slas'].get('SLA-L2', {})
            bad = [k for k, v in r['slas'].items() if not v['ok']]
            print('round %2d  rc=%d  %5.1fs  PASS=%-3s FAIL=%-3s  SLA-L2=%s%s'
                  % (i, r['rc'], r['sec'],
                     r['summary']['pass'] if r['summary'] else '?',
                     r['summary']['fail'] if r['summary'] else '?',
                     l2.get('measured'),
                     ('  <-- FAIL: ' + ','.join(bad)) if bad else ''))
            sys.stdout.flush()
            with open(a.out, 'a', encoding='utf-8') as f:
                f.write(json.dumps(r, ensure_ascii=False) + '\n')
    print('written', a.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
