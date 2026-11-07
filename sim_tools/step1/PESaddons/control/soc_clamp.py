"""B-重 步骤1 自定义环：电池 SOC 积分 + PCS 功率参考钳位。

按材料要求实现（PESaddons 机制：本模块放在 .pes 同级的 PESaddons/control/ 下，
PESLite 加载场景文件时自动 import 并注册进 LOOP_TYPES）：

    dSOC/dt = -P_bess / (eta * E_rated)          （放电为正）
    SOC <= soc_min 且 p_ref > 0（放电）  ->  p_ref 钳位为 0
    SOC >= soc_max 且 p_ref < 0（充电）  ->  p_ref 钳位为 0

边界语义：这是"电池物理极限钳位"（撞墙就停），不是调度策略——
EMS 下发的功率设定值先经过本环钳位，再送入 VSC 的功率参考端口（VSG.p_ref）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from peslite.control import I_AB, V_AB, POWER, Loop, register_loop_type
from peslite.control.blocks import complex_power

__all__ = ["SOCClamp"]


@register_loop_type
class SOCClamp(Loop):
    """电池 SOC 积分环，输出钳位后的有功功率参考。

    inputs : p_ref（EMS 功率设定，pu，放电为正）、v/i（并网点电压/电流，pu，
             本环自算注入有功 p = Re(v * conj(i))，避开采样图里的瞬时环）。
    outputs: p_ref_clamped（钳位后的功率参考，喂 VSG.p_ref）、soc（仅观测）。
    state  : soc。
    """

    @dataclass(frozen=True, kw_only=True)
    class Params:
        e_rated_kwh: float            # 电池额定能量，kWh
        eta: float = 0.95             # 单向效率（材料公式 dSOC/dt = -P/(eta*E)）
        soc_min: float = 0.0
        soc_max: float = 1.0
        soc0: float = 0.5
        period: Optional[float] = None  # 采样周期；装配层自动填 ctrl.period
        type: str = "soc_clamp"

        def __post_init__(self) -> None:
            if not (math.isfinite(self.e_rated_kwh) and self.e_rated_kwh > 0.0):
                raise ValueError("SOCClamp: e_rated_kwh must be finite and positive")
            if not 0.0 < self.eta <= 1.0:
                raise ValueError("SOCClamp: eta must be in (0, 1]")
            if not 0.0 <= self.soc_min < self.soc_max <= 1.0:
                raise ValueError("SOCClamp: need 0 <= soc_min < soc_max <= 1")
            if not self.soc_min <= self.soc0 <= self.soc_max:
                raise ValueError("SOCClamp: soc0 must lie in [soc_min, soc_max]")

    type = "soc_clamp"
    inputs = {"p_ref": POWER, "v": V_AB, "i": I_AB}
    outputs = {"p_ref_clamped": POWER, "soc": POWER}
    state_names = ("soc",)
    flow_inputs = ("p_ref", "v", "i")

    def __init__(self, cfg: Any, unit: Any, startup: Any) -> None:
        super().__init__(cfg, unit, startup)
        self.e_j = cfg.e_rated_kwh * 3.6e6          # kWh -> J
        self.eta = cfg.eta
        self.soc_min, self.soc_max = cfg.soc_min, cfg.soc_max
        self.soc = float(cfg.soc0)
        self.s_base_w = unit.base.s_base            # pu -> W
        self.n_clamped = 0                          # 诊断：钳位生效的拍数
        self.first_clamp_t: Optional[float] = None

    # ---- 内部 ----
    def _inject_power(self, v: Any, i: Any) -> float:
        """并网点注入有功，pu（放电为正）。"""
        return complex_power(v, i).real

    def _clamp(self, p_ref: float) -> float:
        """SOC 撞物理边界就把功率参考夹到 0。"""
        if self.soc <= self.soc_min and p_ref > 0.0:
            return 0.0
        if self.soc >= self.soc_max and p_ref < 0.0:
            return 0.0
        return p_ref

    # ---- 采样执行（pwm_averaging / switching 模式）----
    def initial_outputs(self) -> dict[str, Any]:
        return {"p_ref_clamped": 0.0, "soc": self.soc}

    def sample(self, t: float, inputs: Mapping[str, Any]) -> dict[str, Any]:
        if self.block_period is None:
            raise ValueError("SOCClamp requires sampled control (a period)")
        p = self._inject_power(inputs["v"], inputs["i"])
        p_ref = float(inputs["p_ref"])
        p_out = self._clamp(p_ref)
        if p_out != p_ref:
            self.n_clamped += 1
            if self.first_clamp_t is None:
                self.first_clamp_t = t
        d_soc = -p * self.s_base_w / (self.eta * self.e_j)
        self.soc = min(1.0, max(0.0, self.soc + self.block_period * d_soc))
        return {"p_ref_clamped": p_out, "soc": self.soc}

    # ---- 连续执行（bridge.model: averaging 时走这里）----
    def flow_path(self, p_ref: float, v: Any, i: Any):
        p = self._inject_power(v, i)
        p_out = self._clamp(float(p_ref))
        d_soc = -p * self.s_base_w / (self.eta * self.e_j)
        return p_out, self.soc, d_soc
