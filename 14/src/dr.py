# -*- coding: utf-8 -*-
"""14/ — 需求响应 VPP 场景包（schema v1.12）

把调度给的「120 秒内降 N MW、15 分钟偏差不超 ±10%」这类需求响应指令，
落到事件台账 / 分钟采样 / 偏差考核三张表上。

★ 层位（务必如实，不许含糊）：
  这是**平台层的台账与考核**，不是实时控制回路。07/ 的 0.1 s 循环**不读**本模块
  产出的任何数据。调度功率设定走现有 EXT 契约（IOA 6001 / EXT.P_SETPOINT，
  见 P3/src/rtdb_ext_sink.h 与 07/src/rtdb/ext_setpoints.h）——本模块只做三件事：
    ① 记事件（含容量下限校验）  ② 收分钟采样  ③ 算考核结果。
  三态未到 verified 时，settle() 的 passed 留 NULL，不判达标。

★ 与四问拍板（2026-11-22 用户「按推荐开工」）的对应：
  Q1 聚合容量：只做字段录入 + 下限校验，aggregate_mw 由聚合商汇总后填入，不自建聚合算法。
  Q2 DR 指令：复用 6001 EXT.P_SETPOINT，不新增 IOA（新 IOA 会动 30 行转发表、有撞号风险）。
  Q3 档案/预测：本期不做，显式标「未接入」，不伪造预测值。
  Q4 3 年留存：本期只保证「不提前删」（retention_days=1095），归档策略后置。

★ 静默失败防护：缺数据一律留 NULL 并显式标注，绝不 0 填充冒充正常值。
"""

from __future__ import annotations

import datetime
from typing import Any, Optional

import emsdb  # noqa: E402
import opsconfig  # noqa: E402

# dr_package_state 三态
STATE_UNCONFIGURED = "unconfigured"
STATE_CONFIGURED = "configured"
STATE_VERIFIED = "verified"
STATES = (STATE_UNCONFIGURED, STATE_CONFIGURED, STATE_VERIFIED)

# 合理区间：功率/容量不能为负；偏差百分比不设上界（超了就是超了，交给考核判）
_MIN_POWER = 0.0


class DrError(Exception):
    """可预期的输入错误，由 api.py 转成 400。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _limit(conn, key: str, default: str) -> float:
    """从 ops_config 读阈值（配置是考核判据的唯一来源，不在代码里写死数字）。"""
    return float(opsconfig.config_get(conn, key, default))


def state_of(conn) -> str:
    s = opsconfig.config_get(conn, "dr_package_state", STATE_UNCONFIGURED)
    return s if s in STATES else STATE_UNCONFIGURED


# ---------------------------------------------------------------------
# Q1/Q2 · 事件台账
# ---------------------------------------------------------------------
def create_event(conn, body: dict, username: str) -> dict:
    """建一条需求响应事件。容量下限按 ops_config 校验（辽宁规范口径）。

    ★ 不自建聚合算法：aggregate_mw 由聚合商汇总后填入（Q1）。
    ★ DR 指令本体复用 EXT.P_SETPOINT（6001）：target_kw 即写入该点的功率值（Q2）。
      本函数只记台账，不直接写 RT_DB —— 跨进程下发通道尚未闭合，如实标注。
    """
    event_id = str(body.get("event_id") or "").strip()
    if not event_id:
        raise DrError("缺少 event_id")
    if len(event_id) > 64:
        raise DrError("event_id 过长（上限 64）")
    exists = emsdb.query_value(
        conn, "SELECT 1 FROM dr_event WHERE event_id=?", (event_id,), None)
    if exists:
        raise DrError("事件已存在：" + event_id)

    def num(key, required=True):
        v = body.get(key)
        if v is None or v == "":
            if required:
                raise DrError("缺少字段 " + key)
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise DrError(key + " 必须是数字")
        return f

    start_ts = num("start_ts")
    aggregate_mw = num("aggregate_mw")
    regulation_mw = num("regulation_mw")
    target_kw = num("target_kw", required=False)
    baseline_kw = num("baseline_kw", required=False)
    end_ts = num("end_ts", required=False)

    min_agg = _limit(conn, "dr_min_aggregate_mw", "10")
    min_reg = _limit(conn, "dr_min_regulation_mw", "5")
    if aggregate_mw < min_agg:
        raise DrError("聚合容量 %.3f MW 低于下限 %.3f MW（规范要求 ≥10）"
                      % (aggregate_mw, min_agg))
    if regulation_mw < min_reg:
        raise DrError("调节容量 %.3f MW 低于下限 %.3f MW（规范要求 ≥5）"
                      % (regulation_mw, min_reg))
    if aggregate_mw < _MIN_POWER or regulation_mw < _MIN_POWER:
        raise DrError("容量不能为负")
    if end_ts is not None and end_ts < start_ts:
        raise DrError("end_ts 不能早于 start_ts")

    conn.execute(
        "INSERT INTO dr_event(event_id,start_ts,end_ts,baseline_kw,target_kw,"
        "regulation_mw,aggregate_mw,status,username,note,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, start_ts, end_ts, baseline_kw, target_kw, regulation_mw,
         aggregate_mw, "planned", username, str(body.get("note") or "")[:500],
         _now(), _now()))
    conn.commit()
    got = emsdb.query_one(conn, "SELECT * FROM dr_event WHERE event_id=?", (event_id,))
    if not got:
        raise DrError("事件写入后读不到（静默失败）")
    return dict(got)


def list_events(conn, limit: int = 100) -> list[dict]:
    return emsdb.query(
        conn, "SELECT * FROM dr_event ORDER BY start_ts DESC LIMIT ?", (limit,))


def get_event(conn, event_id: str) -> Optional[dict]:
    row = emsdb.query_one(conn, "SELECT * FROM dr_event WHERE event_id=?", (event_id,))
    return dict(row) if row else None


def set_event_status(conn, event_id: str, status: str) -> dict:
    if status not in ("planned", "active", "completed", "cancelled"):
        raise DrError("未知事件状态：" + str(status))
    cur = conn.execute("UPDATE dr_event SET status=?, updated_at=? WHERE event_id=?",
                       (status, _now(), event_id))
    conn.commit()
    if not cur.rowcount:
        raise DrError("事件不存在：" + event_id)
    return get_event(conn, event_id)


# ---------------------------------------------------------------------
# 分钟采样（D5）
# ---------------------------------------------------------------------
def add_sample(conn, event_id: str, body: dict) -> dict:
    """记一条分钟采样。偏差由本模块算，不信任前端传来的值。

    缺测（actual_kw 为空）时偏差三列留 NULL，不 0 填充 —— 0 偏差会被考核
    误当成「完美响应」，正是最危险的静默失败。
    ★ 采样间隔按 ops_config.dr_sample_interval_s（60s）提示，但不强制等距：
      现场丢帧常态，实际间隔由 ts 差算出（对齐 opsconfig.review 的口径）。
    """
    if not get_event(conn, event_id):
        raise DrError("事件不存在：" + event_id)
    try:
        ts = float(body.get("ts"))
    except (TypeError, ValueError):
        raise DrError("ts 必须是数字")
    exist = emsdb.query_value(
        conn, "SELECT 1 FROM dr_sample WHERE event_id=? AND ts=?", (event_id, ts), None)
    if exist:
        raise DrError("该时刻采样已存在（event_id=%s, ts=%s）" % (event_id, ts))

    target = body.get("target_kw")
    actual = body.get("actual_kw")
    target_f = float(target) if target not in (None, "") else None
    actual_f = float(actual) if actual not in (None, "") else None

    dev_kw = None
    dev_pct = None
    if target_f is not None and actual_f is not None:
        dev_kw = actual_f - target_f
        if abs(target_f) > 1e-9:
            dev_pct = dev_kw / abs(target_f) * 100.0
        else:
            # 目标为 0 时无法算百分比偏差（除零）——留 NULL，不伪造 0
            dev_pct = None

    conn.execute(
        "INSERT INTO dr_sample(event_id,ts,target_kw,actual_kw,deviation_kw,deviation_pct)"
        " VALUES(?,?,?,?,?,?)", (event_id, ts, target_f, actual_f, dev_kw, dev_pct))
    conn.commit()
    return {"event_id": event_id, "ts": ts, "target_kw": target_f,
            "actual_kw": actual_f, "deviation_kw": dev_kw, "deviation_pct": dev_pct}


def list_samples(conn, event_id: str, limit: int = 5000) -> dict:
    rows = emsdb.query(
        conn, "SELECT ts,target_kw,actual_kw,deviation_kw,deviation_pct"
              " FROM dr_sample WHERE event_id=? ORDER BY ts LIMIT ?", (event_id, limit))
    # 实际采样粒度由 ts 差算出，不按配置的 60s 冒充（项目纪律）
    gran = None
    if len(rows) >= 2:
        diffs = [float(rows[i + 1]["ts"]) - float(rows[i]["ts"])
                 for i in range(len(rows) - 1)]
        diffs = [d for d in diffs if d > 0]
        if diffs:
            gran = round(sum(diffs) / len(diffs), 3)
    return {"event_id": event_id, "points": rows, "actual_interval_s": gran,
            "target_interval_s": _limit(conn, "dr_sample_interval_s", "60"),
            "data_note": "实际粒度由 ts 差算出；缺测点偏差留 NULL，不 0 填充。"
                         if rows else "无采样数据（未接入）"}


# ---------------------------------------------------------------------
# 考核算法（纯函数，D6/D7/D11/D12）—— 可单测穷举，不依赖数据库
# ---------------------------------------------------------------------
def evaluate_settlement(samples: list[dict], start_ts: float,
                        response_limit_s: float, deviation_limit_pct: float,
                        window_s: float = 900.0, state: str = STATE_UNCONFIGURED
                        ) -> dict:
    """纯函数：由采样序列算响应时延 + 窗口偏差 + 达标判定。

    参数全部显式传入（阈值来自 ops_config，状态来自 dr_package_state），
    本函数不读库、不读配置 —— 因此可以用任意序列穷举，断言打在行为上。

    ★ 响应时延：从 start_ts 到「首次 |实际-目标|/|目标| ≤ deviation_limit」的秒数。
      从未达标 → response_time_s = None（未接入，不是 0，也不是 999）。
    ★ 15min 窗口：start_ts 起 window_s 秒内，取 |deviation_pct| 最大值。
      窗口内无有效偏差 → max_dev_pct = None。
    ★ 达标：时延 ≤ limit 且 最大偏差 ≤ limit；任一为 None → passed=None（缺数据不判）。
    ★ 三态：state != verified → passed 一律 None（配置未验证，不对外宣称可参与 VPP）。
    """
    if response_limit_s <= 0 or deviation_limit_pct < 0:
        raise DrError("考核阈值非法（响应时限须 >0，偏差限须 ≥0）")

    # 只保留有有效偏差的采样
    valid = [s for s in samples
             if s.get("ts") is not None and s.get("deviation_pct") is not None]
    valid.sort(key=lambda x: float(x["ts"]))

    response_time_s = None
    for s in valid:
        pct = abs(float(s["deviation_pct"]))
        if pct <= deviation_limit_pct:
            response_time_s = round(float(s["ts"]) - float(start_ts), 3)
            break

    win = [s for s in valid
           if 0.0 <= float(s["ts"]) - float(start_ts) <= window_s]
    max_dev = round(max((abs(float(s["deviation_pct"])) for s in win), default=0.0), 3) \
        if win else None
    avg_dev = round(sum(abs(float(s["deviation_pct"])) for s in win) / len(win), 3) \
        if win else None

    passed = None
    if state == STATE_VERIFIED and response_time_s is not None and max_dev is not None:
        passed = 1 if (response_time_s <= response_limit_s
                       and max_dev <= deviation_limit_pct) else 0

    return {
        "response_time_s": response_time_s,
        "max_dev_pct": max_dev,
        "avg_dev_pct": avg_dev,
        "response_limit_s": response_limit_s,
        "deviation_limit_pct": deviation_limit_pct,
        "window_s": window_s,
        "state": state,
        "passed": passed,
        "data_note": "state 非 verified，passed 留 NULL（不判达标）"
                     if state != STATE_VERIFIED else
                     ("采样不足，缺数据项留 NULL 不 0 填充"
                      if response_time_s is None or max_dev is None else ""),
    }


def settle(conn, event_id: str, username: str = "") -> dict:
    """把某事件的采样算出考核结果，落 dr_settlement 表。

    阈值从 ops_config 读（配置是唯一判据来源）；三态未 verified 时 passed 留 NULL。
    """
    ev = get_event(conn, event_id)
    if not ev:
        raise DrError("事件不存在：" + event_id)
    rows = emsdb.query(
        conn, "SELECT ts,target_kw,actual_kw,deviation_pct FROM dr_sample"
              " WHERE event_id=? ORDER BY ts", (event_id,))
    res = evaluate_settlement(
        rows, float(ev["start_ts"]),
        _limit(conn, "dr_response_limit_s", "120"),
        _limit(conn, "dr_deviation_limit_pct", "10"),
        window_s=900.0, state=state_of(conn))
    rule = "resp≤%ss, dev≤±%s%%, window=%ss, state=%s" % (
        res["response_limit_s"], res["deviation_limit_pct"],
        res["window_s"], res["state"])
    conn.execute(
        "INSERT INTO dr_settlement(event_id,window_start,window_end,response_time_s,"
        "max_dev_pct,avg_dev_pct,passed,rule,evaluated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(event_id) DO UPDATE SET window_start=excluded.window_start,"
        " window_end=excluded.window_end, response_time_s=excluded.response_time_s,"
        " max_dev_pct=excluded.max_dev_pct, avg_dev_pct=excluded.avg_dev_pct,"
        " passed=excluded.passed, rule=excluded.rule, evaluated_at=excluded.evaluated_at",
        (event_id, ev["start_ts"], float(ev["start_ts"]) + res["window_s"],
         res["response_time_s"], res["max_dev_pct"], res["avg_dev_pct"],
         res["passed"], rule, _now()))
    conn.commit()
    got = emsdb.query_one(
        conn, "SELECT * FROM dr_settlement WHERE event_id=?", (event_id,))
    if not got:
        raise DrError("考核结果写入后读不到（静默失败）")
    out = dict(got)
    out["data_note"] = res["data_note"]
    return out


def get_settlement(conn, event_id: str) -> dict:
    row = emsdb.query_one(
        conn, "SELECT * FROM dr_settlement WHERE event_id=?", (event_id,))
    if not row:
        return {"event_id": event_id, "status": "未接入",
                "data_note": "尚无考核结果（未配置或未结算）"}
    return dict(row)


# ---------------------------------------------------------------------
# 场景包总览（三态 + 未接入显式化，D9）
# ---------------------------------------------------------------------
def overview(conn) -> dict:
    state = state_of(conn)
    events = len(emsdb.query(conn, "SELECT event_id FROM dr_event LIMIT 1"))
    # Q3：资源档案 / 预测本期不做 —— 显式标注未接入，不伪造值
    return {
        "package": "需求响应 VPP",
        "state": state,
        "state_label": {"unconfigured": "未配置", "configured": "已配置",
                        "verified": "已验证"}.get(state, "未配置"),
        "event_count": events,
        "settlement_enabled": state == STATE_VERIFIED,
        "resource_profile": "未接入",       # Q3：本期不做资源档案
        "forecast": "未接入",               # Q3：本期不做负荷预测
        "control_link": "复用 EXT.P_SETPOINT（6001）",
        "layer_note": "本场景包为平台层台账与考核；实时功率设定走现有 EXT 契约，"
                      "07/ 实时循环不读本模块数据（实时链路待桥接）。",
        "limits": {
            "response_limit_s": _limit(conn, "dr_response_limit_s", "120"),
            "deviation_limit_pct": _limit(conn, "dr_deviation_limit_pct", "10"),
            "sample_interval_s": _limit(conn, "dr_sample_interval_s", "60"),
            "retention_days": _limit(conn, "dr_retention_days", "1095"),
        },
    }
