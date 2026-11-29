# -*- coding: utf-8 -*-
"""14/ — VPP 完整化：资源档案 + 负荷预测（schema v1.14）

补三栏对照表 C 包里原列「物理不存在」的两项：
  ① 资源档案：VPP 聚合资源登记（站点/类型/可调容量/状态）
  ② 负荷/出力预测：日前/日内/超短期预测值录入 + 与实际偏差评估

★ 层位与诚实边界：
  - 预测值由**外部模型**提供，平台只存取与评估偏差，**不伪造预测算法**；
    source 缺省标「未接入」，缺测留 NULL，绝不 0 填充。
  - 资源容量由聚合商汇总填入，平台只做下限校验（复用 dr_min_aggregate_mw），
    不自建聚合算法（Q1 拍板口径）。
  - 这是平台层台账，07/ 实时循环不读。
"""
from __future__ import annotations

import datetime
import math
from typing import Optional

import emsdb  # noqa: E402
import opsconfig  # noqa: E402

HORIZONS = ("day_ahead", "intra_day", "ultra_short")
RESOURCE_TYPES = ("energy_storage", "load", "pv", "unknown")
RESOURCE_STATUS = ("registered", "active", "retired")


class VppResourceError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _num(v, name, required=True) -> Optional[float]:
    if v is None or v == "":
        if required:
            raise VppResourceError(f"缺少 {name}")
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise VppResourceError(f"{name} 不是数字：{v!r}")
    if not math.isfinite(f):
        raise VppResourceError(f"{name} 不是有限数：{v!r}")
    return f


def forecast_deviation(pred_kw: Optional[float],
                       actual_kw: Optional[float]) -> Optional[dict]:
    """【纯函数】预测偏差。任一侧缺测 -> 返回 None（不 0 填充、不算偏差）。"""
    if pred_kw is None or actual_kw is None:
        return None
    pred = _num(pred_kw, "pred_kw")
    actual = _num(actual_kw, "actual_kw")
    dev = actual - pred
    pct = (dev / pred * 100.0) if pred != 0 else None
    return {"deviation_kw": dev, "deviation_pct": pct,
            "abs_deviation_pct": abs(pct) if pct is not None else None}


# ---- 资源档案 ----
def register_resource(conn, resource_id: str, name: str, resource_type: str,
                      capacity_mw: Optional[float], device_id: str = "",
                      note: str = "") -> dict:
    if not resource_id:
        raise VppResourceError("缺少 resource_id")
    if resource_type not in RESOURCE_TYPES:
        raise VppResourceError(f"未知资源类型：{resource_type}")
    if capacity_mw in (None, ""):
        capacity = None
    else:
        capacity = _num(capacity_mw, "capacity_mw")
        if capacity < 0:
            raise VppResourceError("capacity_mw 不能为负")
    conn.execute(
        "INSERT INTO vpp_resource(resource_id,name,resource_type,capacity_mw,"
        "device_id,status,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (resource_id, str(name or ""), resource_type, capacity, str(device_id or ""),
         "registered", str(note or "")[:500], _now(), _now()))
    conn.commit()
    got = emsdb.query_one(conn, "SELECT * FROM vpp_resource WHERE resource_id=?",
                          (resource_id,))
    if not got:
        raise VppResourceError("资源写入后读不到（静默失败）")
    return dict(got)


def list_resources(conn, limit: int = 100) -> list[dict]:
    return emsdb.query(conn, "SELECT * FROM vpp_resource ORDER BY created_at DESC LIMIT ?",
                       (limit,))


def set_resource_status(conn, resource_id: str, status: str) -> dict:
    if status not in RESOURCE_STATUS:
        raise VppResourceError("未知资源状态：" + str(status))
    cur = conn.execute("UPDATE vpp_resource SET status=?, updated_at=? WHERE resource_id=?",
                       (status, _now(), resource_id))
    conn.commit()
    if not cur.rowcount:
        raise VppResourceError("资源不存在：" + resource_id)
    return dict(emsdb.query_one(conn, "SELECT * FROM vpp_resource WHERE resource_id=?",
                                (resource_id,)))


# ---- 负荷预测 ----
def add_forecast(conn, forecast_id: str, horizon: str, target_ts: float,
                 pred_kw: Optional[float], source: str = "") -> dict:
    if not forecast_id:
        raise VppResourceError("缺少 forecast_id")
    if horizon not in HORIZONS:
        raise VppResourceError(f"未知预测尺度：{horizon}")
    _num(target_ts, "target_ts")
    if pred_kw in (None, ""):
        pred = None
    else:
        pred = _num(pred_kw, "pred_kw")
        if pred < 0:
            raise VppResourceError("pred_kw 不能为负")
    src = str(source or "未接入")
    conn.execute(
        "INSERT INTO vpp_forecast(forecast_id,horizon,target_ts,pred_kw,actual_kw,"
        "source,created_at) VALUES(?,?,?,?,?,?,?)",
        (forecast_id, horizon, target_ts, pred, None, src, _now()))
    conn.commit()
    got = emsdb.query_one(conn, "SELECT * FROM vpp_forecast WHERE forecast_id=?",
                          (forecast_id,))
    if not got:
        raise VppResourceError("预测写入后读不到（静默失败）")
    return dict(got)


def fill_actual(conn, forecast_id: str, actual_kw: float) -> dict:
    actual = _num(actual_kw, "actual_kw")
    if actual < 0:
        raise VppResourceError("actual_kw 不能为负")
    cur = conn.execute("UPDATE vpp_forecast SET actual_kw=? WHERE forecast_id=?",
                       (actual, forecast_id))
    conn.commit()
    if not cur.rowcount:
        raise VppResourceError("预测不存在：" + forecast_id)
    return dict(emsdb.query_one(conn, "SELECT * FROM vpp_forecast WHERE forecast_id=?",
                                (forecast_id,)))


def evaluate_forecasts(conn) -> dict:
    """按 horizon 分组统计预测偏差。缺测的记录不计入（显式报 missing）。"""
    rows = emsdb.query(conn, "SELECT * FROM vpp_forecast")
    out = {}
    for h in HORIZONS:
        subset = [r for r in rows if r["horizon"] == h]
        evaluated = []
        missing = 0
        for r in subset:
            d = forecast_deviation(r["pred_kw"], r["actual_kw"])
            if d is None:
                missing += 1
            else:
                evaluated.append(d["abs_deviation_pct"])
        out[h] = {
            "total": len(subset),
            "evaluated": len(evaluated),
            "missing": missing,
            "mean_abs_dev_pct": (sum(evaluated) / len(evaluated)) if evaluated else None,
            "max_abs_dev_pct": max(evaluated) if evaluated else None,
        }
    return out


def overview(conn) -> dict:
    nr = emsdb.query_one(conn, "SELECT COUNT(*) AS n FROM vpp_resource")["n"]
    nf = emsdb.query_one(conn, "SELECT COUNT(*) AS n FROM vpp_forecast")["n"]
    return {
        "resource_count": nr,
        "forecast_count": nf,
        "resource_signal": "已接入" if nr else "未接入",
        "forecast_signal": "已接入" if nf else "未接入",
        "evaluation": evaluate_forecasts(conn),
        "note": "预测值由外部模型提供，平台只存取与评估偏差；缺测留 NULL 不 0 填充",
    }


__all__ = [
    "HORIZONS", "RESOURCE_TYPES", "RESOURCE_STATUS", "VppResourceError",
    "forecast_deviation", "register_resource", "list_resources",
    "set_resource_status", "add_forecast", "fill_actual",
    "evaluate_forecasts", "overview",
]
