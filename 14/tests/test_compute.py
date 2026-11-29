# -*- coding: utf-8 -*-
"""14/ — 智算功率协同包单元测试（v1.13）

覆盖 B 包两项改造：
  ① 爬坡率时间尺度对齐：apply_ramp_limit 纯函数穷举（一步可达/超限夹逼/非法输入）
  ② GPU 负荷信号接入：缺测留 NULL 不 0 填充、source 标注、三态未 verified 不 applied

★ 故障注入（项目纪律：不能只报全绿）：
  - ramp<=0 / dt<=0 / 非有限数 -> 必须拒（不许魔数兜底静默放行）
  - 三态 unconfigured -> applied=0（不声称生效）
判据只看 PASS=/FAIL= 汇总行。
"""
import math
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
    tmp = tempfile.mkdtemp(prefix="ems14_compute_")
    import emsdb
    import opsconfig
    import compute

    conn = emsdb.init_db(os.path.join(tmp, "t.db"))

    # ---- ① 爬坡率包络纯函数 ----
    ok(compute.apply_ramp_limit(120, 100, 10, 5) == 120,
       "B1 目标在一步可达范围内(120-100=20<=50) -> 原值")
    ok(abs(compute.apply_ramp_limit(200, 100, 10, 5) - 150) < 1e-9,
       "B2 超限夹逼到 prev+ramp*dt=150")
    ok(abs(compute.apply_ramp_limit(0, 100, 10, 5) - 50) < 1e-9,
       "B3 下调超限夹逼到 prev-ramp*dt=50")
    ok(abs(compute.apply_ramp_limit(-50, 0, 10, 2) - (-20)) < 1e-9,
       "B4 负功率方向对称夹逼")
    ok(compute.apply_ramp_limit(100, 100, 10, 1) == 100,
       "B5 目标=当前 -> 不变")

    # 故障注入：非法输入必须拒
    for bad_ramp in (0, -5):
        try:
            compute.apply_ramp_limit(120, 100, bad_ramp, 1)
            ok(False, f"B6 ramp={bad_ramp} 应拒却没拒")
        except compute.ComputeError:
            ok(True, f"B6 ramp={bad_ramp} 被拒（不用魔数兜底）")
    try:
        compute.apply_ramp_limit(120, 100, 10, 0)
        ok(False, "B7 dt=0 应拒却没拒")
    except compute.ComputeError:
        ok(True, "B7 dt=0 被拒")
    try:
        compute.apply_ramp_limit(float('inf'), 100, 10, 1)
        ok(False, "B8 非有限数应拒却没拒")
    except compute.ComputeError:
        ok(True, "B8 非有限数被拒")

    # ---- ② GPU 负荷信号接入 ----
    opsconfig.config_set(conn, {"compute_package_state": "verified"}, "tester")
    s = compute.add_load_sample(conn, "S1", 1000.0, 3500.0, "算力调度平台", 1.0)
    ok(s["gpu_power_kw"] == 3500.0 and s["source"] == "算力调度平台",
       "B9 采样带来源与功率值")
    s2 = compute.add_load_sample(conn, "S2", 1001.0, "", "", None)
    ok(s2["gpu_power_kw"] is None, "B10 缺测留 NULL（不 0 填充）")
    ok(s2["source"] == "未接入", "B11 缺来源显式标未接入")
    try:
        compute.add_load_sample(conn, "S3", 1002.0, -10.0)
        ok(False, "B12 负功率应拒却没拒")
    except compute.ComputeError:
        ok(True, "B12 负功率被拒")

    # 三态：verified 时 applied=1
    env = compute.build_envelope(conn, "E1", 1000.0, 4000.0, 3500.0, 1000.0, 1.0)
    ok(env["limited_kw"] == 4000.0 and env["applied"] == 1,
       "B13 verified 态：包络 applied=1")

    # 三态切回 unconfigured：新包络 applied=0（不声称生效）
    opsconfig.config_set(conn, {"compute_package_state": "unconfigured"}, "tester")
    env2 = compute.build_envelope(conn, "E2", 1001.0, 5000.0, 4000.0, 500.0, 1.0)
    ok(env2["applied"] == 0, "B14 未 verified 态：包络只算不 applied（故障注入）")
    ok(env2["limited_kw"] == 4500.0, "B14b 未 verified 仍如实算包络值")

    ov = compute.overview(conn)
    ok(ov["load_signal"] == "已接入" and ov["load_sample_count"] == 2,
       "B15 概览如实显示已接入与采样数")
    ok("毫秒脉冲归 PCS/BBU 固件" in ov["ramp_boundary_note"],
       "B16 概览显式标注时间尺度边界")

    print("PASS=%d FAIL=%d" % (_PASS, _FAIL))
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
