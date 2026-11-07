"""步骤1 聚焦验证 —— 仅两条目标（按用户锁定口径）。

目标1：能否从仿真结果里拿到「母线电压 V_bus」。
目标2：SOC 充满（触顶上限）/ 放完（触底下限）时，功率是否真的被掐住
       ——判据：钳位输出≈0 且 实测净功率≈0，而此时 EMS 的设定仍是非零
         （证明是「被钳位」而非「EMS 没下令」）。

用法：
    C:/Users/17128/.workbuddy/binaries/python/versions/3.13.12/python.exe verify_step1.py
"""

from __future__ import annotations

import math
import os
import sys

import numpy as np
from peslite import Simulation, load

HERE = os.path.dirname(os.path.abspath(__file__))
PES_PATH = os.path.join(HERE, "bess-pcs-soc.pes")
OUT = os.path.join(HERE, "out_verify")

SOC_MIN, SOC_MAX = 0.10, 0.90
T_CHARGE_CMD = 2.0          # .pes 里转充电的事件时刻
VLL_NOM = 690.0             # 母线标称线电压


def rms_last(sig: np.ndarray, t: np.ndarray, sec: float = 0.04) -> float:
    win = max(8, int(round(sec / float(np.median(np.diff(t))))))
    chunk = sig[-win:]
    return float(np.sqrt(np.mean(chunk ** 2)))


def net_mean(sig: np.ndarray, t: np.ndarray, t0: float, t1: float) -> float:
    """带符号净功率均值（钳位的语义是「净充放归零」）。"""
    m = (t >= t0) & (t <= t1)
    return float(np.mean(sig[m])) if m.any() else float("nan")


def abs_mean(sig: np.ndarray, t: np.ndarray, t0: float, t1: float) -> float:
    m = (t >= t0) & (t <= t1)
    return float(np.mean(np.abs(sig[m]))) if m.any() else float("nan")


def main() -> int:
    print("=" * 60)
    print("步骤1 聚焦验证：仅两条目标")
    print("=" * 60)

    params = load(PES_PATH)
    res = Simulation(params).run(out_dir=OUT, name="verify")
    print(f"[仿真] 用时 {res.wall_time:.1f}s  t_end={params.simulation.t_end}s"
          f"  触发(tripped)={res.tripped}\n")

    t = np.asarray(res.t, dtype=float)
    plant = res.plant
    st = res.states
    ts = np.asarray(st["t"], dtype=float)

    # ---------------- 目标1：母线电压可获取 ----------------
    print("--- 目标1：从结果拿到母线电压 V_bus ---")
    try:
        va = np.asarray(plant["pcc.u_a"], dtype=float)
        vb = np.asarray(plant["pcc.u_b"], dtype=float)
        vc = np.asarray(plant["pcc.u_c"], dtype=float)
    except KeyError as e:
        print(f"  [FAIL] 取不到母线电压列：{e}")
        return 1
    steady = t >= 1.0
    vll = float(np.mean([
        rms_last(va[steady], t[steady]),
        rms_last(vb[steady], t[steady]),
        rms_last(vc[steady], t[steady]),
    ])) * math.sqrt(3.0)
    print(f"  取数成功：pcc.u_a/b/c 各 {va.size} 个采样点")
    print(f"  母线线电压 RMS = {vll:.1f} V（标称 {VLL_NOM:.0f} V，"
          f"偏差 {(vll - VLL_NOM) / VLL_NOM * 100:+.1f}%）")
    # 「能拿到」= 非空 + 值为非平凡的合理范围（不卡死阈值，只排除明显异常）
    t1_ok = (va.size > 0) and (500.0 < vll < 800.0)
    print(f"  [{'PASS' if t1_ok else 'FAIL'}] 目标1：母线电压可获取且有合理值\n")

    # ---------------- 目标2：SOC 充满/放完 功率被掐住 ----------------
    print("--- 目标2：SOC 充满 / 放完 时功率被掐住 ---")
    soc = np.asarray(st["pcs1.ctrl.held.SOCClamp.soc_pu"], dtype=float)
    p_lim = np.asarray(st["pcs1.ctrl.held.SOCClamp.p_ref_clamped_pu"], dtype=float)
    p = np.asarray(plant["pcs1.p_pu"], dtype=float)
    p_ref = np.asarray(plant["pcs1.p_ref_pu"], dtype=float)
    print(f"  SOC 实测范围：{soc.min():.3f} ~ {soc.max():.3f}"
          f"（下限 {SOC_MIN} / 上限 {SOC_MAX}）")

    low = ts[soc <= SOC_MIN + 1e-6]
    high = ts[(soc >= SOC_MAX - 1e-6) & (ts > T_CHARGE_CMD)]
    if low.size == 0 or high.size == 0:
        print("  [FAIL] SOC 未触达下限或上限，无法验证钳位")
        return 1
    t_low, t_high = float(low[0]), float(high[0])

    # 放电触底后窗口（避开刚触底的惯性过渡，取 +0.3s 起，到转充电前）
    w0, w1 = t_low + 0.3, T_CHARGE_CMD - 0.1
    lim_low = abs_mean(p_lim, ts, w0, w1)
    pnet_low = net_mean(p, t, w0, w1)
    ref_low = net_mean(p_ref, t, w0, w1)
    print(f"  放电触底 t={t_low:.2f}s：钳位输出|均值|={lim_low:.4f} pu，"
          f"实测净P={pnet_low:+.4f} pu，EMS设定={ref_low:+.2f} pu")

    # 充电触顶后窗口（+0.3s 起，到仿真结束前）
    w2, w3 = t_high + 0.3, float(t[-1]) - 0.1
    lim_high = abs_mean(p_lim, ts, w2, w3)
    pnet_high = net_mean(p, t, w2, w3)
    ref_high = net_mean(p_ref, t, w2, w3)
    print(f"  充电触顶 t={t_high:.2f}s：钳位输出|均值|={lim_high:.4f} pu，"
          f"实测净P={pnet_high:+.4f} pu，EMS设定={ref_high:+.2f} pu")

    # 判据：钳位≈0 且 实测净功率≈0，且此时 EMS 设定仍是非零（证明是「被掐住」）
    clamp_low = (lim_low < 0.01) and (abs(pnet_low) < 0.05) and (ref_low > 0.30)
    clamp_high = (lim_high < 0.01) and (abs(pnet_high) < 0.05) and (ref_high < -0.30)
    print(f"  [{'PASS' if clamp_low else 'FAIL'}] 放电放完：功率被掐住"
          f"（钳位≈0、净功率≈0，而 EMS 仍下令放电 {ref_low:+.2f}）")
    print(f"  [{'PASS' if clamp_high else 'FAIL'}] 充电充满：功率被掐住"
          f"（钳位≈0、净功率≈0，而 EMS 仍下令充电 {ref_high:+.2f}）")

    all_ok = t1_ok and clamp_low and clamp_high
    print("\n" + "=" * 60)
    print(f"结论：{'两条目标均通过' if all_ok else '存在未通过项，需排查'}")
    print("=" * 60)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
