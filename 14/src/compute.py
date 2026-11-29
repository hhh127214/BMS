# -*- coding: utf-8 -*-
"""14/ — 智算功率协同场景包（schema v1.13）

把算力中心（智算 AIDC）的 GPU 负荷信号，转成 EMS 能消化的「秒级功率包络」。
两项能力对应三栏对照表的 B 包改造项：
  ① GPU 负荷信号接入：算力侧推来的功率信号，带时标与来源，缺测留 NULL。
  ② 爬坡率时间尺度对齐：把高频 GPU 功率聚合并经爬坡率限速，得到秒级包络。

★ 层位（务必如实）：
  这是**平台层的适配与台账**，不是实时控制回路。07/ 的 0.1 s 循环不读本模块。
  毫秒级 GPU 脉冲拦截归 PCS/BBU 固件（时间尺度边界），本模块只做秒级包络。
  包络要真正下发时，走 EXT.P_SETPOINT（IOA 6001）经 iec104_client 下发通道，
  且需 command_dispatch_mode=shadow + command_gateway_ext_mode=1 才声称落地。

★ 静默失败防护：
  - gpu_power_kw 缺测留 NULL，绝不 0 填充；
  - 三态未 verified 时，包络只计算、applied=0，不对外声称生效；
  - 爬坡率无效（<=0 或非数）时拒绝计算，不用魔数兜底。
"""
from __future__ import annotations

import datetime
import math
from typing import Any, Optional

import emsdb  # noqa: E402
import opsconfig  # noqa: E402

# 三态（与 dr.py 同款，模式可复用）
STATE_UNCONFIGURED = "unconfigured"
STATE_CONFIGURED = "configured"
STATE_VERIFIED = "verified"
STATES = (STATE_UNCONFIGURED, STATE_CONFIGURED, STATE_VERIFIED)


class ComputeError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _num(v, name: str, required: bool = True) -> Optional[float]:
    if v is None or v == "":
        if required:
            raise ComputeError(f"缺少 {name}")
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ComputeError(f"{name} 不是数字：{v!r}")
    if not math.isfinite(f):
        raise ComputeError(f"{name} 不是有限数：{v!r}")
    return f


def apply_ramp_limit(raw_target_kw: float, prev_kw: float,
                     ramp_kw_per_s: float, dt_s: float) -> float:
    """【核心纯函数】把目标按爬坡率限速到 dt_s 内可达的范围。

    |limited - prev| <= ramp * dt —— GPU 毫秒脉冲在秒级包络里被这个夹逼挡住。
    ★ 判据（穷举可测）：
      - ramp<=0 或 dt<=0 -> 拒（不用 0/魔数兜底，那会静默放行）
      - 目标在一步可达范围内 -> 原值
      - 超出 -> 夹到 prev ± ramp*dt
      - 非有限数 -> 拒
    """
    if not all(math.isfinite(float(x)) for x in (raw_target_kw, prev_kw,
                                                  ramp_kw_per_s, dt_s)):
        raise ComputeError("爬坡计算输入含非有限数")
    if ramp_kw_per_s <= 0:
        raise ComputeError("爬坡率必须 > 0")
    if dt_s <= 0:
        raise ComputeError("时间步长必须 > 0")
    max_delta = ramp_kw_per_s * dt_s
    delta = raw_target_kw - prev_kw
    if abs(delta) <= max_delta:
        return raw_target_kw
    return prev_kw + math.copysign(max_delta, delta)


def add_load_sample(conn, sample_id: str, ts: float, gpu_power_kw: Optional[float],
                    source: str = "", granularity_s: Optional[float] = None,
                    note: str = "") -> dict:
    """录一条 GPU 负荷采样。gpu_power_kw=None 时留 NULL（缺测不 0 填充）。"""
    if not sample_id:
        raise ComputeError("缺少 sample_id")
    _num(ts, "ts")
    if gpu_power_kw == "" or gpu_power_kw is None:
        gpu_power_kw = None       # 缺测留 NULL，不 0 填充
    else:
        gpu_power_kw = _num(gpu_power_kw, "gpu_power_kw")
        if gpu_power_kw < 0:
            raise ComputeError("gpu_power_kw 不能为负")
    if granularity_s == "" or granularity_s is None:
        granularity_s = None
    else:
        granularity_s = _num(granularity_s, "granularity_s")
        if granularity_s <= 0:
            raise ComputeError("granularity_s 必须 > 0")
    src = str(source or "未接入")
    conn.execute(
        "INSERT INTO compute_load_sample(sample_id,ts,gpu_power_kw,source,"
        "granularity_s,note) VALUES(?,?,?,?,?,?)",
        (sample_id, ts, gpu_power_kw, src, granularity_s, str(note or "")[:500]))
    conn.commit()
    got = emsdb.query_one(conn, "SELECT * FROM compute_load_sample WHERE sample_id=?",
                          (sample_id,))
    if not got:
        raise ComputeError("采样写入后读不到（静默失败）")
    return dict(got)


def list_load_samples(conn, limit: int = 100) -> list[dict]:
    return emsdb.query(
        conn, "SELECT * FROM compute_load_sample ORDER BY ts DESC LIMIT ?", (limit,))


def build_envelope(conn, envelope_id: str, ts: float, raw_target_kw: float,
                   prev_kw: float, ramp_kw_per_s: float, dt_s: float,
                   note: str = "") -> dict:
    """算一条秒级功率包络。三态未 verified 时 applied=0（只算不声称生效）。"""
    if not envelope_id:
        raise ComputeError("缺少 envelope_id")
    _num(ts, "ts")
    raw = _num(raw_target_kw, "raw_target_kw")
    prev = _num(prev_kw, "prev_kw")
    ramp = _num(ramp_kw_per_s, "ramp_kw_per_s")
    dts = _num(dt_s, "dt_s")
    limited = apply_ramp_limit(raw, prev, ramp, dts)

    state = opsconfig.config_get(conn, "compute_package_state", STATE_UNCONFIGURED)
    applied = 1 if state == STATE_VERIFIED else 0
    conn.execute(
        "INSERT INTO compute_power_envelope(envelope_id,ts,raw_target_kw,limited_kw,"
        "ramp_kw_per_s,applied,note) VALUES(?,?,?,?,?,?,?)",
        (envelope_id, ts, raw, limited, ramp, applied, str(note or "")[:500]))
    conn.commit()
    got = emsdb.query_one(conn, "SELECT * FROM compute_power_envelope WHERE envelope_id=?",
                          (envelope_id,))
    if not got:
        raise ComputeError("包络写入后读不到（静默失败）")
    return dict(got)


def list_envelopes(conn, limit: int = 100) -> list[dict]:
    return emsdb.query(
        conn, "SELECT * FROM compute_power_envelope ORDER BY ts DESC LIMIT ?", (limit,))


def overview(conn) -> dict:
    """给前端的概览：三态、两项能力状态、缺数据显式标注。"""
    state = opsconfig.config_get(conn, "compute_package_state", STATE_UNCONFIGURED)
    ns = emsdb.query_one(conn, "SELECT COUNT(*) AS n FROM compute_load_sample")["n"]
    ne = emsdb.query_one(conn, "SELECT COUNT(*) AS n FROM compute_power_envelope")["n"]
    return {
        "state": state,
        "load_signal": "已接入" if ns else "未接入",
        "load_sample_count": ns,
        "envelope_count": ne,
        "ramp_boundary_note": "毫秒脉冲归 PCS/BBU 固件；EMS 只做秒级功率包络",
        "dispatch_note": "真正下发需 command_dispatch_mode=shadow 且网关 --ext-rt-db",
    }


__all__ = [
    "STATES", "STATE_UNCONFIGURED", "STATE_CONFIGURED", "STATE_VERIFIED",
    "ComputeError", "apply_ramp_limit", "add_load_sample", "list_load_samples",
    "build_envelope", "list_envelopes", "overview",
]
