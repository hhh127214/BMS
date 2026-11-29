"""14/ — 最小 IEC 60870-5-104 主站客户端（只发「设点命令」，带回执校验）

为什么存在这个文件
------------------
下发通道的断点在「14/ 平台层 → P3 网关命令口(2404)」之间：P3 写入侧
(rtdb_ext_sink.h) 与 07/ 消费侧 (ext_setpoints.h) 都完好，缺的只是平台侧
的 producer。本模块就是那个 producer。

两个下发入口
------------
1) dispatch_setpoint() —— **生产入口**。包装现成 P3/build/iec104_master.exe，
   复用它验证过的完整 IEC104 会话（STARTDT→对钟→总召唤→序号管理→设点），
   但**不看它恒为 0 的退出码**（main_master.cpp:366），而是解析它 stdout 的
   「命令确认 : 肯定 N / 否定 M」作为成功判据。
2) send_setpoint() —— 纯协议最小主站（帧构造 + 逐帧解析 ACT_CON.negative），
   用于验证帧格式与判据逻辑、单测覆盖。实测发现 lib60870 从站要求主站走完整
   上线流程（对钟+总召唤+I 帧序号连续），跳过会导致命令不被受理(10054)，
   故纯协议版**不作为生产下发路径**，仅保留作协议能力验证与教学。

为什么不只看退出码：main_master.cpp:366 恒 return 0，命令被否定确认时退出码
仍是 0 —— 靠退出码判定会把「网关拒绝」伪装成「下发成功」，正是头号红线。

设计纪律
--------
- 纯 Python 标准库，零三方依赖（与 14/ 其余部分一致）。
- 不假装：连不上 / 超时 / 否定确认 / 无确认行 -> 一律 DispatchResult(ok=False)，
  调用方据此如实呈现。
- 不做「是否真落地」的承诺：网关在 DRY-RUN(--accept-commands) 模式下也会回
  肯定确认但值不落地（main_gateway.cpp:102-112）。因此 ok=True 只代表
  「网关受理了命令」，落地与否由调用方结合网关模式 (ops_config) 另行标注，
  本模块不越权声称「设备已执行」。
- 参数（host/port/ca）由调用方从 uplinkconf 读取后传入，本模块不自带配置，
  避免「界面填的和实际连的不是一个」。

IEC 60870-5-104 帧格式（仅本模块用到的部分）
--------------------------------------------
APCI (4 字节控制域)：
  STARTDT_ACT = 07 00 00 00 ; STARTDT_CON = 0B 00 00 00
  I 帧：控制域 byte0 = (send_seq<<1)&0xFE, byte1 = send_seq>>7,
        byte2 = (recv_seq<<1)&0xFE, byte3 = recv_seq>>7 （低位为 0）
ASDU：
  TypeID(1) C_SE_NC_1=50 | NumIX(1) | COT(1, 6=ACT) | CA(2,LE) | IOA(3,LE)
  | value(4, float32 LE) | QOS(1)
  确认 ASDU 回 COT=7(ACT_CON)，negative 位在 COT 字节的 bit7 (0x80)。
"""
from __future__ import annotations

import os
import socket
import struct
import subprocess
from dataclasses import dataclass
from typing import Optional

# ---- ASDU 常量 --------------------------------------------------------
TYPE_C_SE_NC_1 = 50          # 短浮点设点命令（带时标）
COT_ACTIVATION = 6           # 激活
COT_ACTIVATION_CON = 7       # 激活确认
COT_ACTIVATION_TERM = 10     # 激活终止（可选等待）
NEGATIVE_MASK = 0x80         # COT 字节高位 = 否定确认

IOA_P_SETPOINT = 6001        # EXT.P_SETPOINT 的 IOA（point_map_default.csv:46）


@dataclass
class DispatchResult:
    """一次下发的结果。ok 只代表网关回肯定确认，不代表设备已执行。"""
    ok: bool
    reason: str
    ioa: int = IOA_P_SETPOINT
    value: float = 0.0
    negative: bool = False
    cot: Optional[int] = None
    got_act_con: bool = False
    got_act_term: bool = False

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "reason": self.reason, "ioa": self.ioa,
            "value": self.value, "negative": self.negative, "cot": self.cot,
            "act_con": self.got_act_con, "act_term": self.got_act_term,
        }


class DispatchError(Exception):
    """参数错误（调用方 bug），不是链路失败。"""
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def build_start_dt() -> bytes:
    """U 帧 STARTDT_ACT 的完整 APDU（68 04 + 控制域 07 00 00 00）。

    ★ 必须是完整 APDU；只发 4 字节控制域会被从站当非法帧直接断连
      （实测 WinError 10054）—— bare control field 不是 APDU。
    """
    return bytes([0x68, 0x04, 0x07, 0x00, 0x00, 0x00])


def build_i_frame(send_seq: int, recv_seq: int, asdu: bytes) -> bytes:
    """把 ASDU 包成 I 帧（APCI 4 字节 + ASDU）。序号按 7 位模 32768。"""
    s = send_seq & 0x7FFF
    r = recv_seq & 0x7FFF
    apci = bytes([
        (s << 1) & 0xFE,
        (s >> 7) & 0xFF,
        (r << 1) & 0xFE,
        (r >> 7) & 0xFF,
    ])
    return b"\x68" + bytes([len(asdu)]) + apci + asdu


def build_s_frame(recv_seq: int) -> bytes:
    """S 帧（确认收到的 I 帧，不携带数据）。Nr = recv_seq。"""
    r = recv_seq & 0x7FFF
    return bytes([0x68, 0x04, 0x01, 0x00, (r << 1) & 0xFE, (r >> 7) & 0xFF])


def build_c_se_nc_1(ca: int, ioa: int, value: float) -> bytes:
    """构造 C_SE_NC_1 的 ASDU（NumIX=1, COT=ACT, 短浮点值, QOS=0）。"""
    if ca < 0 or ca > 65535:
        raise DispatchError(f"公共地址 CA 越界：{ca}")
    if ioa < 0 or ioa > 0xFFFFFF:
        raise DispatchError(f"IOA 越界：{ioa}")
    asdu = bytearray()
    asdu.append(TYPE_C_SE_NC_1)          # TypeID
    asdu.append(1)                        # NumIX：1 个信息对象
    asdu.append(COT_ACTIVATION)           # COT = 激活
    asdu += struct.pack("<H", ca)         # CA，小端
    asdu += struct.pack("<I", ioa)[:3]    # IOA，3 字节小端
    asdu += struct.pack("<f", value)      # 短浮点设点
    asdu.append(0)                        # QOS
    return bytes(asdu)


def i_frame_seq(apdu: bytes) -> Optional[int]:
    """从 I 帧 APDU 提取对方的发送序号 Ns（控制域 byte0/byte1）。非 I 帧返回 None。"""
    if len(apdu) < 6 or apdu[0] != 0x68:
        return None
    ctl = apdu[2]
    if ctl & 0x01:          # 最低位 1 = U/S 帧
        return None
    # lib60870 编码：byte0=(Ns<<1)&0xFE（低 7 位在 bit1..7），byte1=(Ns>>7)&0xFF
    return ((ctl & 0xFE) >> 1) | (apdu[3] << 7)


def parse_act_con(frame: bytes) -> Optional[dict]:
    """从一帧完整 APDU 里解析命令确认。

    返回 None 表示这帧不是我们要的确认（例如总召唤数据/时钟同步），
    调用方应继续收下一帧，而不是当成失败。
    """
    # APDU: 68 LEN APCI(4) ASDU...  —— 最小 6 字节
    if len(frame) < 8 or frame[0] != 0x68:
        return None
    ln = frame[1]
    if len(frame) < ln + 2:
        return None
    apci = frame[2:6]
    ctl = apci[0]
    # 只认 I 帧（控制域 byte0 最低位 = 0）；U/S 帧跳过
    if ctl & 0x01:
        return None
    asdu = frame[6:2 + ln]
    if len(asdu) < 7:
        return None
    type_id = asdu[0]
    if type_id != TYPE_C_SE_NC_1:
        return None
    cot_byte = asdu[2]
    cot = cot_byte & 0x7F
    if cot not in (COT_ACTIVATION_CON, COT_ACTIVATION_TERM):
        return None
    negative = bool(cot_byte & NEGATIVE_MASK)
    ca = struct.unpack("<H", asdu[3:5])[0]
    ioa = int.from_bytes(asdu[5:8], "little") if len(asdu) >= 8 else -1
    return {"type": type_id, "cot": cot, "negative": negative,
            "ca": ca, "ioa": ioa}


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """收满 n 字节；对端关闭/超时抛 OSError。"""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("对端关闭连接")
        buf += chunk
    return bytes(buf)


def _recv_apdu(sock: socket.socket, timeout_s: float) -> bytes:
    """收一个完整 APDU：先 2 字节 68 LEN，再 LEN 字节。"""
    sock.settimeout(timeout_s)
    head = _recv_exact(sock, 2)
    if head[0] != 0x68:
        raise OSError("非法 APDU 起始字节 0x%02X" % head[0])
    ln = head[1]
    return head + _recv_exact(sock, ln)


def send_setpoint(host: str, port: int, ca: int, ioa: int, value: float,
                  timeout_s: float = 3.0, recv_apdu=None) -> DispatchResult:
    """下发一个设点命令并等待确认。

    ★ 唯一成功判据：收到 IOA/CA 匹配的 ACT_CON(cot=7) 且 negative=False。
      - 连不上 / 超时 / 无确认 -> ok=False + reason
      - 否定确认 (negative=True) -> ok=False + reason（网关明确拒绝/未落地）
      - 肯定确认 -> ok=True（仅代表网关受理）

    recv_apdu: 仅用于测试的注入点（签名 (sock, timeout_s) -> bytes）。
              生产路径为 None，走真实 socket。
    """
    try:
        if not host or port <= 0:
            return DispatchResult(False, f"目标地址无效 host={host!r} port={port}")
        ca = int(ca); ioa = int(ioa); value = float(value)
    except (TypeError, ValueError) as e:
        return DispatchResult(False, f"参数类型错误：{e}")

    getter = recv_apdu or _recv_apdu
    try:
        with socket.create_connection((host, port), timeout=timeout_s) as sock:
            sock.sendall(build_start_dt())

            # ★ I 帧序号管理（实测踩坑）：网关 STARTDT 后会立刻推周期遥测 I 帧，
            #   我发命令的 I 帧若 recv_seq 仍为 0，lib60870 判定序号错误 -> 10054 断连。
            #   所以发命令前先收干已经到达的帧，累计对方 I 帧数作为我的 recv_seq。
            #   注意：STARTDT_CON 与遥测帧可能粘在同一批字节里，_recv_apdu 会逐帧拆开。
            startdt_ok = False
            peer_i_frames = 0
            pre_buffer = []
            try:
                for _ in range(32):
                    f = getter(sock, 0.25)
                    pre_buffer.append(f)
                    if len(f) >= 6 and f[0] == 0x68 and f[2:6] == bytes([0x0B, 0, 0, 0]):
                        startdt_ok = True
                    if i_frame_seq(f) is not None:
                        peer_i_frames += 1
            except (socket.timeout, TimeoutError, OSError):
                pass

            # ★ 先发 S 帧确认已收的遥测 I 帧（lib60870 从站要求主站确认，
            #   否则会重发并最终断连；现成 main_master 由库自动做这件事）。
            if peer_i_frames > 0:
                sock.sendall(build_s_frame(peer_i_frames))

            # recv_seq = 我已收到的对方 I 帧数；send_seq = 0（我方首次发 I 帧）
            cmd = build_i_frame(0, peer_i_frames, build_c_se_nc_1(ca, ioa, value))
            sock.sendall(cmd)

            got_con = False
            got_term = False
            neg = False
            last_cot = None
            # 先看预收缓冲里有没有确认，再继续收新帧；非确认帧跳过。
            candidate_frames = list(pre_buffer)
            for _ in range(16):
                if not candidate_frames:
                    try:
                        candidate_frames.append(getter(sock, timeout_s))
                    except (socket.timeout, TimeoutError):
                        break
                frame = candidate_frames.pop(0)
                info = parse_act_con(frame)
                if info is None:
                    continue
                if info["ca"] not in (ca, 0) or info["ioa"] not in (ioa, 0):
                    continue  # 别的命令的确认，忽略
                last_cot = info["cot"]
                if info["cot"] == COT_ACTIVATION_TERM:
                    got_term = True
                    continue
                got_con = True
                neg = info["negative"]
                # 若否定确认，无需再等终止帧
                if neg:
                    break
                # 肯定确认后找 ACT_TERM（激活终止）。终止帧不是成功前提，
                # 仅作记录。优先消费已缓存帧，再短超时收一帧。
                term_frames = list(candidate_frames)  # 预收阶段剩下的
                if not term_frames:
                    try:
                        term_frames = [getter(sock, min(timeout_s, 0.5))]
                    except (socket.timeout, TimeoutError, OSError):
                        term_frames = []
                for nf in term_frames:
                    ninfo = parse_act_con(nf)
                    if ninfo and ninfo["cot"] == COT_ACTIVATION_TERM and \
                            ninfo["ioa"] in (ioa, 0) and not ninfo["negative"]:
                        got_term = True
                break

            if not got_con:
                extra = "" if startdt_ok else "（未收到 STARTDT_CON）"
                return DispatchResult(False, "超时未收到命令确认" + extra,
                                      ioa, value, cot=last_cot)

            if neg:
                return DispatchResult(False, "网关回否定确认（拒绝/未落地）",
                                      ioa, value, negative=True, cot=last_cot,
                                      got_act_con=True, got_act_term=got_term)

            return DispatchResult(True, "网关回肯定确认（受理；落地与否取决于网关模式）",
                                  ioa, value, cot=last_cot,
                                  got_act_con=True, got_act_term=got_term)

    except OSError as e:
        return DispatchResult(False, f"链路失败：{e}", ioa, value)
    except DispatchError as e:
        return DispatchResult(False, e.message, ioa, value)


# ---------------------------------------------------------------------
# 生产下发入口：包装 main_master + 解析 stdout 判据
# ---------------------------------------------------------------------
def parse_master_stdout(text: str) -> tuple[bool, int, int]:
    """解析 iec104_master 的汇总行，返回 (有肯定确认, 肯定数, 否定数)。

    ★ 只认「命令确认 : 肯定 N / 否定 M」这一行（main_master.cpp:354 打印）。
      main_master 恒 return 0，所以退出码不能作判据；这行才是网关回执的真相源。
      N/M 用正则提取，避免匹配到别的数字行。
    """
    import re
    m = re.search(r"命令确认\s*:\s*肯定\s*(\d+)\s*/\s*否定\s*(\d+)", text)
    if not m:
        return False, 0, 0
    pos, neg = int(m.group(1)), int(m.group(2))
    return pos > 0 and neg == 0, pos, neg


def dispatch_setpoint(host: str, port: int, ca: int, ioa: int, value: float,
                      master_exe: Optional[str] = None,
                      timeout_s: float = 12.0) -> DispatchResult:
    """【生产入口】通过 main_master 下发设点，用 stdout 汇总行判定成功。

    成功判据（缺一不可）：
      - 子进程 rc == 0
      - stdout 有「命令确认 : 肯定 N / 否定 M」且 N>=1, M==0
    任一不满足 -> ok=False + reason（绝不假装成功）。

    master_exe: iec104_master.exe 路径；None 时按项目默认位置推断。
    """
    if master_exe is None:
        here = os.path.dirname(os.path.abspath(__file__))
        master_exe = os.path.join(here, "..", "..", "P3", "build", "iec104_master.exe")
    master_exe = os.path.abspath(master_exe)
    if not os.path.isfile(master_exe):
        return DispatchResult(False, f"主站模拟器不存在：{master_exe}", ioa, value)

    cmd = [master_exe, "--host", str(host), "--port", str(port),
           "--ca", str(ca), "--seconds", "3", "--gi-interval", "0",
           "--set", str(ioa), str(value)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return DispatchResult(False, f"下发超时（>{timeout_s}s）", ioa, value)
    except OSError as e:
        return DispatchResult(False, f"无法启动主站模拟器：{e}", ioa, value)

    out = proc.stdout.decode("utf-8", "replace")
    has_pos, pos, neg = parse_master_stdout(out)
    if proc.returncode != 0:
        return DispatchResult(False, f"主站异常退出 rc={proc.returncode}", ioa, value)
    if neg > 0:
        return DispatchResult(False, f"网关否定确认 {neg} 次（拒绝/未落地）",
                              ioa, value, negative=True, got_act_con=pos > 0)
    if not has_pos:
        reason = "未收到命令确认（网关可能未受理/未 listen/对端被拒）"
        if "连不上" in out or "FATAL" in out:
            reason = "连不上网关：" + next((l for l in out.splitlines() if "FATAL" in l), "")[:80]
        return DispatchResult(False, reason, ioa, value)
    return DispatchResult(True, f"网关肯定确认 {pos} 次（受理；落地与否取决于网关模式）",
                          ioa, value, cot=COT_ACTIVATION_CON, got_act_con=True)


__all__ = [
    "DispatchResult", "DispatchError", "IOA_P_SETPOINT",
    "TYPE_C_SE_NC_1", "COT_ACTIVATION_CON", "COT_ACTIVATION_TERM",
    "build_start_dt", "build_i_frame", "build_s_frame", "build_c_se_nc_1",
    "parse_act_con", "parse_master_stdout",
    "send_setpoint", "dispatch_setpoint",
]
