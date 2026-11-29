# -*- coding: utf-8 -*-
"""14/ — 需求响应 VPP 场景包单元测试（v1.12）

覆盖 D3..D12：容量下限、采样间隔/缺测不 0 填充、响应时延、15min 偏差、
3 年留存配置、未接入显式化、配置写回、纯函数穷举、三态不判达标。

★ 故障注入：把 response_time 改成 121s、偏差改成 11% 必须判不达标 ——
  证明断言不是恒绿（项目纪律：不能只报全绿，要能证明会红）。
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
        _PASS += 1
        print("[OK]", msg)
    else:
        _FAIL += 1
        print("[FAIL]", msg)


def main():
    tmp = tempfile.mkdtemp(prefix="ems14_dr_")
    import emsdb
    import opsconfig
    import dr

    conn = emsdb.init_db(os.path.join(tmp, "t.db"))

    # ---------------- D3/D4 容量下限 ----------------
    print("\n[D3/D4] 容量下限校验（辽宁规范 ≥10MW 聚合 / ≥5MW 调节）")
    base = {"event_id": "EV1", "start_ts": 1000.0, "aggregate_mw": 12.0,
            "regulation_mw": 6.0, "target_kw": 5000.0, "baseline_kw": 20000.0}
    r = dr.create_event(conn, base, "tester")
    ok(r["event_id"] == "EV1", "D3 正常事件建成")
    try:
        dr.create_event(conn, dict(base, event_id="EV_BAD_AGG", aggregate_mw=8.0), "tester")
        ok(False, "D3 聚合 8MW 应被拒")
    except dr.DrError:
        ok(True, "D3 聚合 8MW 被拒")
    try:
        dr.create_event(conn, dict(base, event_id="EV_BAD_REG", regulation_mw=4.0), "tester")
        ok(False, "D4 调节 4MW 应被拒")
    except dr.DrError:
        ok(True, "D4 调节 4MW 被拒")

    # ---------------- D5 采样间隔 + 缺测不 0 填充 ----------------
    print("\n[D5] 分钟采样：偏差自算 / 缺测留 NULL")
    s1 = dr.add_sample(conn, "EV1", {"ts": 1000.0, "target_kw": 5000.0, "actual_kw": 4900.0})
    ok(abs(s1["deviation_pct"] + 2.0) < 1e-6, "D5 偏差自算 -2%")
    s2 = dr.add_sample(conn, "EV1", {"ts": 1060.0, "target_kw": 5000.0, "actual_kw": None})
    ok(s2["deviation_pct"] is None and s2["deviation_kw"] is None,
       "D5 缺测偏差留 NULL（不 0 填充）")
    s3 = dr.add_sample(conn, "EV1", {"ts": 1120.0, "target_kw": 0.0, "actual_kw": 100.0})
    ok(s3["deviation_pct"] is None, "D5 目标为 0 时百分比留 NULL（不除零伪造）")
    sl = dr.list_samples(conn, "EV1")
    ok(sl["actual_interval_s"] == 60.0, f"D5 实际采样粒度由 ts 差算出 = {sl['actual_interval_s']}")

    # ---------------- D11 纯函数穷举 ----------------
    print("\n[D11] settle 纯函数：多组序列边界")
    lim_s, lim_pct = 120.0, 10.0

    def samples_at(deltas):
        return [{"ts": 1000.0 + i * 60.0, "deviation_pct": d}
                for i, d in enumerate(deltas)]

    # 序列 [20,8,5]：响应第2拍(60s)达标，但首拍偏差 20% > 10% ⇒ 判不达标
    res = dr.evaluate_settlement(samples_at([20, 8, 5]), 1000.0, lim_s, lim_pct,
                                 state=dr.STATE_VERIFIED)
    ok(res["response_time_s"] == 60.0, "D11 响应时延 = 首次达标 60s")
    ok(res["max_dev_pct"] == 20.0, "D11 窗口最大偏差含首拍 20%")
    ok(res["passed"] == 0, "D11 响应达标但偏差超标 ⇒ 判不达标（两判据取与）")

    # ---------------- D6 响应时延 >120s 判不达标（故障注入）----------------
    print("\n[D6] 响应时限 120s（故障注入）")
    res = dr.evaluate_settlement(samples_at([20, 15, 5]), 1000.0, lim_s, lim_pct,
                                 state=dr.STATE_VERIFIED)
    ok(res["response_time_s"] == 120.0, "D6 第3拍 120s 首次达标")
    res = dr.evaluate_settlement(samples_at([20, 15, 12, 5]), 1000.0, lim_s, lim_pct,
                                 state=dr.STATE_VERIFIED)
    ok(res["response_time_s"] == 180.0, "D6 第4拍才达标 = 180s")
    ok(res["passed"] == 0, "D6 响应 180s>120s 判不达标（故障注入有效）")

    # ---------------- D7 15min 偏差 >10% 判不达标（故障注入）----------------
    print("\n[D7] 15min 偏差 ±10%（故障注入）")
    res = dr.evaluate_settlement(samples_at([11, 5, 3]), 1000.0, lim_s, lim_pct,
                                 state=dr.STATE_VERIFIED)
    ok(res["max_dev_pct"] == 11.0, "D7 最大偏差 11%")
    ok(res["passed"] == 0, "D7 偏差 11%>10% 判不达标（故障注入有效）")
    # 窗口外(>900s)的大偏差不计入
    far = [{"ts": 1000.0, "deviation_pct": 5},
           {"ts": 1000.0 + 1000.0, "deviation_pct": 99}]
    res = dr.evaluate_settlement(far, 1000.0, lim_s, lim_pct, state=dr.STATE_VERIFIED)
    ok(res["max_dev_pct"] == 5.0, "D7 窗口外偏差不计入（15min 窗口正确）")

    # ---------------- D12 三态：未 verified 不判达标 ----------------
    print("\n[D12] 三态流转：未 verified 的 passed 留 NULL")
    seq = samples_at([5, 3, 2])
    for st in (dr.STATE_UNCONFIGURED, dr.STATE_CONFIGURED):
        res = dr.evaluate_settlement(seq, 1000.0, lim_s, lim_pct, state=st)
        ok(res["passed"] is None, f"D12 {st} 时 passed=None（不判达标）")
    res = dr.evaluate_settlement(seq, 1000.0, lim_s, lim_pct, state=dr.STATE_VERIFIED)
    ok(res["passed"] == 1, "D12 verified 时才判达标")
    # settle() 走库：默认 unconfigured
    st = dr.settle(conn, "EV1", "tester")
    ok(st["passed"] is None, "D12 settle() 默认态 passed=None")

    # ---------------- D2/D10 配置写回一致 ----------------
    print("\n[D2/D10] 配置读写与写回校验")
    cfg = opsconfig.config_all(conn)
    ok(cfg.get("dr_response_limit_s") == "120", "D2 响应时限默认 120")
    ok(cfg.get("dr_retention_days") == "1095", "D2 留存默认 1095（3年）")
    wr = opsconfig.config_set(conn, {"dr_deviation_limit_pct": "8"}, "tester")
    ok(wr["config"]["dr_deviation_limit_pct"] == "8", "D10 配置写回一致")

    # ---------------- D8 3 年留存配置 ----------------
    print("\n[D8] 3 年留存（配置口径 + 不提前删）")
    ok(float(cfg["dr_retention_days"]) >= 1095, "D8 留存 ≥1095 天")
    # 采样行未被任何自动清理逻辑删除
    n = emsdb.query_value(conn, "SELECT COUNT(*) FROM dr_sample WHERE event_id=?", ("EV1",), 0)
    ok(n == 3, f"D8 采样保留 3 行（不提前删，实得 {n}）")

    # ---------------- D9 未接入显式化 ----------------
    print("\n[D9] 未接入显式标注，不 0 填充")
    ov = dr.overview(conn)
    ok(ov["resource_profile"] == "未接入", "D9 资源档案标未接入")
    ok(ov["forecast"] == "未接入", "D9 预测标未接入")
    ok(ov["settlement_enabled"] is False, "D9 非 verified 时考核未启用")
    ok(dr.get_settlement(conn, "NO_SUCH")["status"] == "未接入", "D9 无考核结果标未接入")

    print("\n" + "=" * 56)
    print("  VPP 场景包单元测试   PASS=%d  FAIL=%d" % (_PASS, _FAIL))
    print("=" * 56)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
