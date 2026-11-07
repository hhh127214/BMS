"""B-重 步骤1 验收脚本：PESLite 单次仿真跑通 + 提取 V_bus + 确认 SOC 钳位生效。

对应流程图步骤1的四个验收点：
    · 1台PCS（VSC+SOC）        —— 场景文件 bess-pcs-soc.pes
    · 场站母线                 —— pcc 母线 + 外电网 Thevenin 等值
    · 提取 V_bus               —— pcc.u_a/b/c 时序 -> 相/线电压 RMS
    · 确认 SOC 钳位生效        —— 放电到 soc_min 后功率被夹到 0；充电到 soc_max 后同样

运行：
    C:/Users/17128/.workbuddy/binaries/python/versions/3.13.12/python.exe run_step1.py
"""

from __future__ import annotations

import math
import os
import sys

import numpy as np
from peslite import Simulation, load

HERE = os.path.dirname(os.path.abspath(__file__))
PES_PATH = os.path.join(HERE, "bess-pcs-soc.pes")
OUT_DIR = os.path.join(HERE, "out")

F0 = 50.0
SOC_MIN, SOC_MAX = 0.10, 0.90
T_CHARGE_CMD = 2.0          # 转充电事件时刻（对齐 .pes）
RESULTS = []


def check(name: str, ok: bool, detail: str) -> None:
    RESULTS.append((name, ok, detail))
    print(f"  [{'OK ' if ok else 'FAIL'}] {name}: {detail}")


def rms_last(sig: np.ndarray, t: np.ndarray, seconds: float = 0.04) -> float:
    """取末段整数个工频周期窗的 RMS。"""
    win = max(8, int(round(seconds / float(np.median(np.diff(t))))))
    chunk = sig[-win:]
    return float(np.sqrt(np.mean(chunk ** 2)))


def window_mean(abs_sig: np.ndarray, t: np.ndarray, t0: float, t1: float) -> float:
    m = (t >= t0) & (t <= t1)
    return float(np.mean(abs_sig[m])) if m.any() else float("nan")


def window_net(sig: np.ndarray, t: np.ndarray, t0: float, t1: float) -> float:
    """带符号净功率均值——钳位的语义是「净充放停止」，不是瞬时功率恒零
    （VSG 惯性滑行会围绕 0 有小幅振荡，属设计内的物理过渡）。"""
    m = (t >= t0) & (t <= t1)
    return float(np.mean(sig[m])) if m.any() else float("nan")


def main() -> int:
    print("[1/4] 加载场景（PESaddons 自动发现 SOCClamp）并单次跑 PESLite ...")
    params = load(PES_PATH)
    sim = Simulation(params)
    res = sim.run(out_dir=OUT_DIR, name="step1")
    print(f"      用时 {res.wall_time:.1f}s  t_end={params.simulation.t_end}s  "
          f"tripped={res.tripped}")

    t = np.asarray(res.t, dtype=float)
    plant = res.plant

    # ---- V_bus：场站母线三相电压时序 -> RMS ----
    print("[2/4] 提取 V_bus（场站母线 pcc 三相电压）...")
    va = np.asarray(plant["pcc.u_a"], dtype=float)
    vb = np.asarray(plant["pcc.u_b"], dtype=float)
    vc = np.asarray(plant["pcc.u_c"], dtype=float)
    dt = float(np.median(np.diff(t)))
    steady = t >= 1.0          # 并网+爬坡之后
    rms_a = rms_last(va[steady], t[steady])
    rms_b = rms_last(vb[steady], t[steady])
    rms_c = rms_last(vc[steady], t[steady])
    v_ll = float(np.mean([rms_a, rms_b, rms_c])) * math.sqrt(3.0)
    print(f"      相电压 RMS = {rms_a:.1f}/{rms_b:.1f}/{rms_c:.1f} V"
          f"   线电压 RMS ≈ {v_ll:.1f} V（690V 标称）")
    check("V_bus 幅值合理", abs(v_ll - 690.0) / 690.0 < 0.10,
          f"线电压 RMS {v_ll:.1f} V vs 标称 690 V（偏差 {abs(v_ll-690)/6.9:.1f}%）")

    # ---- SOC 与功率时序 ----
    # SOC / 钳位输出在 states.csv（控制器 held outputs 进状态表），功率在 plant.csv
    st = res.states
    t_s = np.asarray(st["t"], dtype=float)
    soc = np.asarray(st["pcs1.ctrl.held.SOCClamp.soc_pu"], dtype=float)
    p_lim = np.asarray(st["pcs1.ctrl.held.SOCClamp.p_ref_clamped_pu"], dtype=float)
    p = np.asarray(plant["pcs1.p_pu"], dtype=float)        # 实测注入有功（gfm 日志）
    p_ref = np.asarray(plant["pcs1.p_ref_pu"], dtype=float)  # EMS 原始设定（日志）
    print(f"      提取 soc({soc.size}点) p({p.size}点) — SOC 初值 {soc[0]:.3f}")

    # ---- 放电钳位 ----
    print("[3/4] SOC 钳位验收 ...")
    hit_min = t_s[soc <= SOC_MIN + 1e-6]
    check("放电至 SOC 下限", hit_min.size > 0,
          f"SOC 最小 {soc.min():.4f} / 下限 {SOC_MIN}"
          + (f"，首次触底 t={hit_min[0]:.2f}s" if hit_min.size else "，未触底"))
    if hit_min.size:
        t1 = float(hit_min[0])
        # 钳位后、转充电前：净功率应≈0，而 EMS 设定仍是 +0.5
        p_after = window_net(p, t, t1 + 0.2, T_CHARGE_CMD - 0.05)
        lim_after = window_mean(np.abs(p_lim), t_s, t1 + 0.2, T_CHARGE_CMD - 0.05)
        ref_then = float(np.mean(p_ref[(t > t1 + 0.2) & (t < T_CHARGE_CMD - 0.05)]))
        check("放电钳位生效（净功率被夹到0）", abs(p_after) < 0.05 and lim_after < 0.01,
              f"触底后净 P 均值 {p_after:+.4f} pu，钳位输出 |均值| {lim_after:.4f} pu"
              f"（EMS 设定仍 {ref_then:.2f} pu）")
        p_before = window_mean(np.abs(p), t, 0.8, min(t1, T_CHARGE_CMD) - 0.05)
        check("钳位前确实在放电", p_before > 0.35,
              f"触底前实测 |P|均值 {p_before:.3f} pu（设定 0.5 pu）")

    # ---- 充电钳位 ----
    hit_max = t_s[(soc >= SOC_MAX - 1e-6) & (t_s > T_CHARGE_CMD)]
    check("充电至 SOC 上限", hit_max.size > 0,
          f"SOC 最大 {soc.max():.4f} / 上限 {SOC_MAX}"
          + (f"，首次触顶 t={hit_max[0]:.2f}s" if hit_max.size else "，未触顶"))
    if hit_max.size:
        t2 = float(hit_max[0])
        p_after2 = window_net(p, t, t2 + 0.2, float(t[-1]) - 0.05)
        lim_after2 = window_mean(np.abs(p_lim), t_s, t2 + 0.2, float(t[-1]) - 0.05)
        check("充电钳位生效（净功率被夹到0）", abs(p_after2) < 0.05 and lim_after2 < 0.01,
              f"触顶后净 P 均值 {p_after2:+.4f} pu，钳位输出 |均值| {lim_after2:.4f} pu")
        p_chg = window_mean(np.abs(p), t, T_CHARGE_CMD + 0.4, min(t2, float(t[-1])) - 0.05)
        check("充电段确实在充电", p_chg > 0.35,
              f"充电段实测 |P|均值 {p_chg:.3f} pu（设定 -0.5 pu）")

    # ---- 汇总 ----
    print("[4/4] 验收汇总 ...")
    n_fail = sum(1 for _, ok, _ in RESULTS if not ok)
    for name, ok, detail in RESULTS:
        print(f"      [{'PASS' if ok else 'FAIL'}] {name}")
    print(f"结论：{'步骤1 全部通过' if n_fail == 0 else f'{n_fail} 项未过，需排查'}"
          f"（结果目录 {OUT_DIR}）")
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
