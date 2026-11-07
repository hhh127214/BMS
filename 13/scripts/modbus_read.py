# -*- coding: utf-8 -*-
"""最小 Modbus TCP 客户端（FC03 保持寄存器 / FC04 输入寄存器），零第三方依赖。

为什么单独写它：完善点清单 C1 的判据是「从站寄存器值 == 指令值，
**以量测为准，非 execute 返回值**」。从站自己报的值、被测进程自己报的值
都不算独立证据 —— 必须有一个**第三方观测者**去真读一次对端的寄存器。

只做「读」这一件事，够用即可；不写成通用库。

两个区必须能分别读，因为 13/ 的点表把数据**分区**放（见 modbus_point_map.h）：
    FC04 输入寄存器 —— MEAS.*（P_LOAD/P_PV/P_BAT/P_GRID/SOC/T_C/SOH）+ 全部 CFG.*
    FC03 保持寄存器 —— CMD.P_BAT / CMD.P_UPPER / CMD.P_LOWER  ← 指令写入落这里
读错区不报错、只读到一片 0，是典型的静默失败，所以功能码必须由调用方显式给。

用法：
    python scripts/modbus_read.py --port 15020 --fc 4 --addr 0 --qty 12
    python scripts/modbus_read.py --port 15020 --fc 3 --addr 0 --qty 6 [--json]
"""
import argparse
import json
import socket
import struct
import sys

# MBAP 头 + PDU 的最小实现。事务号随意（单连接单请求），协议号 0、长度自算。
FC_READ_HOLDING = 0x03
FC_READ_INPUT = 0x04


def build_request(tid, unit_id, addr, qty, fc=FC_READ_HOLDING):
    if fc not in (FC_READ_HOLDING, FC_READ_INPUT):
        raise ValueError('只支持 FC03/FC04，收到 0x%02x' % fc)
    pdu = struct.pack('>BHH', fc, addr, qty)
    mbap = struct.pack('>HHHB', tid, 0, len(pdu) + 1, unit_id)
    return mbap + pdu


def read_holding(host, port, addr, qty, unit_id=1, timeout=3.0, fc=FC_READ_HOLDING):
    """读 qty 个寄存器，返回 list[int]（原始 16 位值）。fc=3 保持 / 4 输入。"""
    s = socket.create_connection((host, int(port)), timeout=timeout)
    try:
        s.sendall(build_request(1, unit_id, addr, qty, fc))
        # MBAP(7) + fc(1) + bytecount(1) + 数据
        hdr = _recv_exact(s, 7)
        _, _, length, _ = struct.unpack('>HHHB', hdr)
        body = _recv_exact(s, length - 1)
        fc = body[0]
        if fc & 0x80:
            raise RuntimeError('从站回异常码 fc=0x%02x exception=%d'
                               % (fc, body[1] if len(body) > 1 else -1))
        if fc not in (FC_READ_HOLDING, FC_READ_INPUT):
            raise RuntimeError('功能码不符: 0x%02x' % fc)
        nbytes = body[1]
        payload = body[2:2 + nbytes]
        if len(payload) != nbytes or nbytes % 2 != 0:
            raise RuntimeError('字节数不符: bytecount=%d 实收=%d' % (nbytes, len(payload)))
        return list(struct.unpack('>%dH' % (nbytes // 2), payload))
    finally:
        s.close()


def _recv_exact(s, n):
    buf = b''
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise RuntimeError('连接被对端关闭（收到 %d/%d 字节）' % (len(buf), n))
        buf += chunk
    return buf


def regs_to_f32(regs, idx, word_order='high'):
    """把两个 16 位寄存器按字序解成 float。

    ★ 字序是现场第一大坑（AB/CD vs CD/AB），这里显式要求调用方给，
      不猜 —— 猜错了不报错、只算错数。
    """
    lo, hi = regs[idx], regs[idx + 1]
    raw = struct.pack('>HH', lo, hi) if word_order == 'high' \
        else struct.pack('>HH', hi, lo)
    return struct.unpack('>f', raw)[0]


def main():
    ap = argparse.ArgumentParser(description='最小 Modbus TCP 读寄存器（FC03/FC04）')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', required=True)
    ap.add_argument('--fc', type=int, default=3, choices=[3, 4],
                    help='3=保持寄存器(CMD) 4=输入寄存器(MEAS/CFG)')
    ap.add_argument('--addr', type=int, default=0)
    ap.add_argument('--qty', type=int, default=8)
    ap.add_argument('--unit', type=int, default=1)
    ap.add_argument('--json', action='store_true', help='输出 JSON（给驱动脚本解析）')
    a = ap.parse_args()
    try:
        regs = read_holding(a.host, a.port, a.addr, a.qty, a.unit, fc=a.fc)
    except Exception as e:
        if a.json:
            print(json.dumps({'ok': False, 'error': str(e)}))
        else:
            print('[FAIL] %s' % e)
        return 1
    if a.json:
        print(json.dumps({'ok': True, 'addr': a.addr, 'fc': a.fc, 'regs': regs}))
    else:
        print('fc=%d addr=%d qty=%d' % (a.fc, a.addr, a.qty))
        for i, v in enumerate(regs):
            print('  [%2d] %d (0x%04X)' % (a.addr + i, v, v))
    return 0


if __name__ == '__main__':
    sys.exit(main())
