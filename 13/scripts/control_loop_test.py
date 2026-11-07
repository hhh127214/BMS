# -*- coding: utf-8 -*-
"""C1 控闭环**跨进程**实测：EMS 下发 → Modbus 写 → 从站寄存器 → 第三方回读。

为什么要这个脚本
----------------
完善点清单 C1 的缺口是：§63 只实测了「录」（--record 能把数据采回来），
而「平台/07/ 下发指令 → 设备真的收到」这一段**没有任何实测记录**。
13/tests 的 T24 已经在**进程内**证明过写会生效，但从站跑在被测进程里，
它自己报的寄存器值不算独立证据 —— 判据原话是「以量测为准，非 execute 返回值」。

所以这里把链条拉成三个独立进程：
    ① 从站进程  13/build/fake_slave.exe     （被写的一方）
    ② 主站进程  07/build/main_field.exe      （下发的一方，记 CSV）
    ③ 观测进程  本脚本 + modbus_read.py      （谁都不信，自己去读寄存器）

证据链
------
    A. 07/ 自己记的 CSV 最后一拍 p_cmd / p_upper / p_lower
    B. 观测进程从从站真读回来的 CMD.P_BAT / CMD.P_UPPER / CMD.P_LOWER
    A 与 B 必须相等 —— 一方自述、一方实测，对上才叫"指令真的落到了设备"。

两组场景
--------
  --follow 关：从站静态。只证明「③ 写生效」。
              此时 mean_err 必然很大（设备不动），**不是**闭环失败。
  --follow 开：从站把收到的指令回灌成 MEAS.P_BAT，模拟一台会动的 PCS。
              额外证明「④ 设备跟随」—— 下一拍量测看得到上一拍的指令。
两种失败长得几乎一样（都是误差大），必须靠 --follow 分开，否则会误判。

用法
----
    python scripts/control_loop_test.py                 # 默认两组都跑
    python scripts/control_loop_test.py --only follow   # 只跑跟随场景
退出码 0 = 全过；1 = 有断言失败。
"""
import argparse
import csv
import io
import json
import os
import socket
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT_13 = os.path.dirname(HERE)
ROOT = os.path.dirname(ROOT_13)

SLAVE = os.path.join(ROOT_13, 'build', 'fake_slave.exe')
MASTER = os.path.join(ROOT, '07', 'build', 'main_field.exe')
READER = os.path.join(HERE, 'modbus_read.py')
CSV_OUT = os.path.join(ROOT_13, 'build', 'ctrl_loop_verify.csv')

# 与 13/src/modbus_point_map.h 一致。**不要**在这里改字序 ——
# 点表里 MEAS.P_BAT 是刻意用低字在前的（见该文件顶部），写死就绕过陷阱了。
CMD_P_BAT, CMD_P_UPPER, CMD_P_LOWER = 0, 2, 4   # 保持寄存器
MEAS_P_BAT = 4                                  # 输入寄存器，低字在前
TOL = 1e-3


class Fail(Exception):
    pass


def _py():
    return sys.executable


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_port(port, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            c = socket.create_connection(('127.0.0.1', port), timeout=0.5)
            c.close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def read_regs(port, fc, addr, qty):
    """经**独立进程**读寄存器 —— 观测者不能复用主站的连接/缓存。"""
    r = subprocess.run([_py(), READER, '--port', str(port), '--fc', str(fc),
                        '--addr', str(addr), '--qty', str(qty), '--json'],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise Fail('回读失败 rc=%d: %s' % (r.returncode, (r.stderr or r.stdout or '')[:200]))
    line = (r.stdout or '').strip().splitlines()[-1]
    d = json.loads(line)
    if not d.get('ok'):
        raise Fail('回读返回 not ok: %s' % d)
    return d['regs']


def f32(regs, i, low_word_first=False):
    lo, hi = regs[i], regs[i + 1]
    raw = struct.pack('>HH', hi, lo) if low_word_first else struct.pack('>HH', lo, hi)
    return struct.unpack('>f', raw)[0]


def last_csv_row(path):
    with io.open(path, encoding='utf-8-sig', errors='replace') as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise Fail('CSV 没有数据行: %s' % path)
    return rows[-1]


def run_scenario(follow, steps, dt, checks, log):
    tag = 'follow' if follow else 'static'
    print('\n' + '=' * 66)
    print('  场景: %s（从站%s）' % (tag, '会跟随指令' if follow else '静态不动'))
    print('=' * 66)

    port = free_port()
    args = [SLAVE, '--port', str(port), '--hold-ms', '120000']
    if follow:
        args.append('--follow')
    slave = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True)
    try:
        if not wait_port(port):
            raise Fail('从站 %d 端口没起来' % port)

        if os.path.isfile(CSV_OUT):
            os.remove(CSV_OUT)
        cmd = [MASTER, '--device', 'modbus', '--host', '127.0.0.1',
               '--port', str(port), '--control', '--steps', str(steps),
               '--dt', str(dt), '--record', CSV_OUT]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        out = (r.stdout or '') + (r.stderr or '')
        if r.returncode != 0:
            raise Fail('main_field 退出码 %d\n%s' % (r.returncode, out[-1500:]))

        # ---- ⑦ 第三方回读（观测进程，独立连接）----
        hr = read_regs(port, 3, 0, 6)        # 保持寄存器：CMD 三点
        ir = read_regs(port, 4, 0, 12)       # 输入寄存器：MEAS 七点

        got_p_bat = f32(hr, CMD_P_BAT)
        got_upper = f32(hr, CMD_P_UPPER)
        got_lower = f32(hr, CMD_P_LOWER)
        meas_p_bat = f32(ir, MEAS_P_BAT, low_word_first=True)

        row = last_csv_row(CSV_OUT)
        exp_cmd = float(row['P_cmd_kW'])
        exp_upper = float(row['P_upper'])
        exp_lower = float(row['P_lower'])
        exp_actual = float(row['P_actual_kW'])

        print('  从站保持寄存器（第三方回读）:')
        print('    CMD.P_BAT   = %10.3f    (07/ CSV 记的 p_cmd  = %10.3f)' % (got_p_bat, exp_cmd))
        print('    CMD.P_UPPER = %10.3f    (07/ CSV 记的 p_upper= %10.3f)' % (got_upper, exp_upper))
        print('    CMD.P_LOWER = %10.3f    (07/ CSV 记的 p_lower= %10.3f)' % (got_lower, exp_lower))
        print('  从站输入寄存器（第三方回读）:')
        print('    MEAS.P_BAT  = %10.3f    (07/ CSV 记的 p_actual=%10.3f)' % (meas_p_bat, exp_actual))

        def close(a, b, tol=TOL):
            return abs(a - b) <= tol * max(1.0, abs(b))

        # ---- 断言 ----
        checks.ok(close(got_p_bat, exp_cmd),
                  'CMD.P_BAT 寄存器 == CSV 末拍 p_cmd（%.3f vs %.3f）' % (got_p_bat, exp_cmd))
        checks.ok(close(got_upper, exp_upper),
                  'CMD.P_UPPER 寄存器 == CSV 末拍 p_upper（%.3f vs %.3f）' % (got_upper, exp_upper))
        checks.ok(close(got_lower, exp_lower),
                  'CMD.P_LOWER 寄存器 == CSV 末拍 p_lower（%.3f vs %.3f）' % (got_lower, exp_lower))
        # 指令不为零，避免"两边都是 0"这种假通过
        checks.ok(abs(got_p_bat) > 1e-6,
                  '指令值非零（排除"两边都 0"的假通过）：%.3f' % got_p_bat)
        # 权限区间硬不变量：p_cmd 必须落在 [p_lower, p_upper]
        checks.ok(got_lower - TOL <= got_p_bat <= got_upper + TOL,
                  '硬不变量 p_cmd ∈ [p_lower, p_upper]（%.3f ∈ [%.3f, %.3f]）'
                  % (got_p_bat, got_lower, got_upper))

        if follow:
            # 设备跟随：量测应当≈上一拍指令（滞后一拍，用末两拍比对更稳，
            # 这里退一步用"量测已经离开初始值"作为弱判据，避免拍间抖动误伤）
            checks.ok(abs(meas_p_bat - (-50.0)) > 1.0,
                      '设备跟随：MEAS.P_BAT 已离开初值 -50.0（实测 %.3f）' % meas_p_bat)
            checks.ok(abs(meas_p_bat - exp_cmd) < 1.0,
                      '设备跟随：MEAS.P_BAT ≈ 末拍指令（%.3f vs %.3f）' % (meas_p_bat, exp_cmd))
        else:
            # 静态从站：量测必须**纹丝不动**，否则说明我们以为没写、其实写了
            checks.ok(abs(meas_p_bat - (-50.0)) < TOL,
                      '静态从站：MEAS.P_BAT 保持初值 -50.0（实测 %.3f）' % meas_p_bat)
        log.append((tag, got_p_bat, exp_cmd, meas_p_bat))
    finally:
        slave.terminate()
        try:
            slave.wait(timeout=5)
        except Exception:
            slave.kill()


class Checks(object):
    def __init__(self):
        self.n = 0
        self.bad = 0

    def ok(self, cond, desc):
        self.n += 1
        if cond:
            print('    [PASS] %s' % desc)
        else:
            self.bad += 1
            print('    [FAIL] %s' % desc)


def main():
    ap = argparse.ArgumentParser(description='C1 控闭环跨进程实测')
    ap.add_argument('--only', choices=['static', 'follow'], default=None)
    ap.add_argument('--steps', type=int, default=20)
    ap.add_argument('--dt', type=float, default=0.5)
    a = ap.parse_args()

    for p in (SLAVE, MASTER, READER):
        if not os.path.isfile(p):
            print('[FAIL] 缺少 %s（先构建 13/ 与 07/）' % p)
            return 1

    checks = Checks()
    log = []
    t0 = time.time()
    if a.only in (None, 'static'):
        run_scenario(False, a.steps, a.dt, checks, log)
    if a.only in (None, 'follow'):
        run_scenario(True, a.steps, a.dt, checks, log)

    print('\n' + '=' * 66)
    print('  C1 控闭环实测：%d 断言，失败 %d，用时 %.1fs' % (checks.n, checks.bad, time.time() - t0))
    print('=' * 66)
    if checks.bad:
        print('[FAIL] 控闭环实测未通过')
        return 1
    print('[PASS] 控闭环实测通过 —— 指令已由第三方回读证实落到从站寄存器')
    return 0


if __name__ == '__main__':
    sys.exit(main())
