# -*- coding: utf-8 -*-
"""14/ — IEC104 下发客户端单元测试（下发通道闭合 / 影子验证模式）

覆盖 D1..D10：帧构造、确认解析、四种回执判据（肯定/否定/超时/链路失败）、
CA/IOA 不匹配忽略、DRY-RUN 不假装落地。

★ 故障注入（项目纪律：不能只报全绿）：
  - 否定确认(negative=true) 必须 ok=False —— 证明不是恒 True
  - ACT_CON 带错误 IOA 必须被忽略 -> 超时失败 —— 证明不是见到确认就认
  - 连不上必须 ok=False —— 证明异常路径不吞
判据只看 PASS=/FAIL= 汇总行。纯内存桩，不连真实网关。
"""
import os
import socket
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

_PASS = 0
_FAIL = 0


def ok(cond, msg):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print("[OK]", msg)
    else:
        _FAIL += 1
        print("[FAIL]", msg)


def apdu_i_frame(cot_byte, ca, ioa, type_id=50):
    """构造确认帧 APDU（I 帧 + C_SE_NC_1 确认 ASDU）。"""
    asdu = bytearray()
    asdu.append(type_id)
    asdu.append(1)
    asdu.append(cot_byte)
    asdu += struct.pack("<H", ca)
    asdu += struct.pack("<I", ioa)[:3]
    asdu += struct.pack("<f", 0.0)
    asdu.append(0)
    # I 帧 APCI：send/recv 序号 0
    apci = bytes([0x00, 0x00, 0x00, 0x00])
    return b"\x68" + bytes([len(asdu)]) + apci + bytes(asdu)


STARTDT_CON = bytes([0x68, 0x04, 0x0B, 0x00, 0x00, 0x00])


def make_getter(frames):
    """按序返回帧；耗尽后抛 socket.timeout 模拟"再无确认"。首帧恒 STARTDT_CON。"""
    seq = [STARTDT_CON] + list(frames)
    state = {"i": 0}

    def getter(sock, timeout_s):
        if state["i"] >= len(seq):
            raise socket.timeout("no more frames")
        f = seq[state["i"]]
        state["i"] += 1
        return f
    return getter


class FakeSock:
    def __init__(self, *a, **k):
        pass
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def settimeout(self, *a):
        pass
    def sendall(self, *a):
        pass
    def recv(self, *a):
        return b""


def run_with(frames, monkeypatch_create=None):
    import iec104_client as c
    # 用注入 recv_apdu + 打桩 socket.create_connection，避免真实网络
    old = socket.create_connection
    socket.create_connection = monkeypatch_create or (lambda *a, **k: FakeSock())
    try:
        return c.send_setpoint("127.0.0.1", 2404, 1, 6001, 120.5,
                               recv_apdu=make_getter(frames))
    finally:
        socket.create_connection = old


def main():
    import iec104_client as c

    # ---- 帧构造 ----
    ok(c.build_start_dt() == bytes([0x68, 0x04, 0x07, 0, 0, 0]),
       "D1 STARTDT_ACT 完整 APDU 正确（68 04 + 控制域）")
    asdu = c.build_c_se_nc_1(1, 6001, 120.5)
    ok(asdu[0] == 50 and asdu[2] == 6, "D2 C_SE_NC_1 TypeID=50/COT=ACT")
    ok(struct.unpack("<H", asdu[3:5])[0] == 1, "D3 CA 小端编码正确")
    ok(int.from_bytes(asdu[5:8], "little") == 6001, "D4 IOA 3 字节小端 = 6001")
    ok(abs(struct.unpack("<f", asdu[8:12])[0] - 120.5) < 1e-3, "D5 设点值 float32 正确")
    fr = c.build_i_frame(0, 0, asdu)
    ok(fr[0] == 0x68 and fr[1] == len(asdu), "D6 I 帧长度域正确")

    # ---- 确认解析 ----
    pos = apdu_i_frame(0x07, 1, 6001)           # COT=7 肯定
    neg = apdu_i_frame(0x87, 1, 6001)           # COT=7|0x80 否定
    info = c.parse_act_con(pos)
    ok(info is not None and info["cot"] == 7 and not info["negative"], "D7 肯定确认解析：cot=7/negative=0")
    info = c.parse_act_con(neg)
    ok(info is not None and info["negative"], "D8 否定确认解析：negative=1")
    ok(c.parse_act_con(apdu_i_frame(0x07, 1, 6001, type_id=1)) is None,
       "D9 非 C_SE_NC_1 确认被忽略")

    # ---- 回执判据（故障注入核心）----
    r = run_with([pos])
    ok(r.ok and r.got_act_con, "D10 肯定确认 -> ok=True")
    r = run_with([neg])
    ok((not r.ok) and r.negative, "D11 否定确认 -> ok=False（故障注入：不恒 True）")
    r = run_with([])
    ok((not r.ok) and "超时" in r.reason, "D12 无确认 -> 超时失败")
    wrong_ioa = apdu_i_frame(0x07, 1, 9999)
    r = run_with([wrong_ioa])
    ok((not r.ok) and "超时" in r.reason, "D13 错误 IOA 确认被忽略 -> 超时（不见到确认就认）")
    term = apdu_i_frame(0x0A, 1, 6001)
    r = run_with([pos, term])
    ok(r.ok and r.got_act_term, "D14 肯定 + 激活终止 -> ok=True 且记 act_term")

    # 链路失败：create_connection 抛 OSError
    def boom(*a, **k):
        raise OSError("connection refused")
    r = run_with([pos], monkeypatch_create=boom)
    ok((not r.ok) and "链路失败" in r.reason, "D15 连不上 -> ok=False（异常不吞）")

    # 参数错误
    r = c.send_setpoint("", 0, 1, 6001, 100)
    ok(not r.ok, "D16 无效地址 -> 失败而非崩溃")

    # ---- 生产判据：main_master stdout 解析（不看恒 0 退出码）----
    good = "命令确认       : 肯定 1 / 否定 0\n [OK] 通信正常"
    ok(c.parse_master_stdout(good) == (True, 1, 0), "D17 stdout 肯定1否定0 -> 成功判据")
    bad = "命令确认       : 肯定 0 / 否定 1\n"
    ok(c.parse_master_stdout(bad) == (False, 0, 1), "D18 stdout 否定确认 -> 失败判据（故障注入）")
    none = "[FATAL] 连不上 127.0.0.1:2404"
    ok(c.parse_master_stdout(none) == (False, 0, 0), "D19 无确认行 -> 失败判据")
    mixed = "收到 ASDU : 12\n命令确认 : 肯定 2 / 否定 0\n总召唤 : 1"
    ok(c.parse_master_stdout(mixed) == (True, 2, 0), "D20 从多行里精确提取确认汇总")

    print("PASS=%d FAIL=%d" % (_PASS, _FAIL))
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
