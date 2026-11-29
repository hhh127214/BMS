# -*- coding: utf-8 -*-
"""14/ — VPP 完整化单元测试（v1.14）：资源档案 + 负荷预测

覆盖：
  - 资源登记/状态流转/容量下限与负数拒绝
  - 预测录入（horizon 枚举、缺测 NULL 不 0 填充、来源标注）
  - forecast_deviation 纯函数（缺测 None、零 pred 不除零）
  - evaluate_forecasts 分组统计（缺测不计入，显式报 missing）

★ 故障注入：缺测必须留 NULL、非法 horizon/类型必须拒。
判据只看 PASS=/FAIL= 汇总行。
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

_PASS = 0
_FAIL = 0


def ok(cond, msg):
    global _PASS, _FAIL
    if cond:
        _PASS += 1; print("[OK]", msg)
    else:
        _FAIL += 1; print("[FAIL]", msg)


def main():
    tmp = tempfile.mkdtemp(prefix="ems14_vppres_")
    import emsdb
    import vpp_resource as v

    conn = emsdb.init_db(os.path.join(tmp, "t.db"))

    # ---- 预测偏差纯函数 ----
    d = v.forecast_deviation(100.0, 110.0)
    ok(abs(d["deviation_kw"] - 10) < 1e-9 and abs(d["deviation_pct"] - 10) < 1e-9,
       "V1 预测偏差 kw/pct 正确")
    ok(v.forecast_deviation(100.0, None) is None, "V2 缺实际值 -> 不算偏差（不 0 填充）")
    ok(v.forecast_deviation(None, 110.0) is None, "V3 缺预测值 -> 不算偏差")
    ok(v.forecast_deviation(0.0, 10.0)["deviation_pct"] is None,
       "V4 pred=0 不除零（pct 留 None）")

    # ---- 资源档案 ----
    r = v.register_resource(conn, "R1", "园区储能", "energy_storage", 12.5, "DEV-01")
    ok(r["capacity_mw"] == 12.5 and r["status"] == "registered", "V5 资源登记成功")
    r = v.set_resource_status(conn, "R1", "active")
    ok(r["status"] == "active", "V6 资源状态流转")
    try:
        v.register_resource(conn, "R2", "", "bogus", 5)
        ok(False, "V7 非法类型应拒却没拒")
    except v.VppResourceError:
        ok(True, "V7 非法资源类型被拒")
    try:
        v.register_resource(conn, "R3", "", "load", -1)
        ok(False, "V8 负容量应拒却没拒")
    except v.VppResourceError:
        ok(True, "V8 负容量被拒")

    # ---- 预测录入 ----
    f = v.add_forecast(conn, "F1", "day_ahead", 1000.0, 500.0, "外部预测模型")
    ok(f["pred_kw"] == 500.0 and f["source"] == "外部预测模型", "V9 预测录入带来源")
    f2 = v.add_forecast(conn, "F2", "intra_day", 1000.0, "", "")
    ok(f2["pred_kw"] is None and f2["source"] == "未接入", "V10 缺预测留 NULL 且标未接入")
    try:
        v.add_forecast(conn, "F3", "bogus", 1000.0, 500.0)
        ok(False, "V11 非法 horizon 应拒却没拒")
    except v.VppResourceError:
        ok(True, "V11 非法预测尺度被拒")

    v.fill_actual(conn, "F1", 540.0)
    ev = v.evaluate_forecasts(conn)
    ok(ev["day_ahead"]["evaluated"] == 1 and ev["day_ahead"]["missing"] == 0,
       "V12 日前预测有实际值 -> 计入评估")
    ok(abs(ev["day_ahead"]["mean_abs_dev_pct"] - 8.0) < 1e-6,
       "V13 日前预测平均偏差 8%")
    ok(ev["intra_day"]["missing"] == 1 and ev["intra_day"]["evaluated"] == 0,
       "V14 日内缺实际值 -> 显式报 missing 不计入")
    ok(ev["ultra_short"]["total"] == 0, "V15 超短期无数据 -> total=0")

    ov = v.overview(conn)
    ok(ov["resource_signal"] == "已接入" and ov["forecast_signal"] == "已接入",
       "V16 概览如实显示接入状态")

    print("PASS=%d FAIL=%d" % (_PASS, _FAIL))
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
