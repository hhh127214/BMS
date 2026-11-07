#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""19/ 面板指示灯驱动 —— 把 EMS 业务状态映射到工控机 GPIO 灯。

三灯语义（判据来源：`docs/规划/工控机指示灯映射方案-2026-10-29.md` 的"实测修正"节）：

  led1（告警）  灭=无告警 / 常亮=有未消告警 / 快闪=存在 FAULT/EMERGENCY 级
  led2（数据）  灭=EMS 服务全挂 / 常亮=服务全健康 / 慢闪=有服务异常
  sys-led      **不接管**（内核心跳 trigger 保留 —— 那是"系统还活着"的底线证据）

状态源（都是设备上真实可查的，不造数）：
  · led2 ← systemd 两个单元是否 active：ems_site（运行时）+ ems-platform（网站）
  · led1 ← 14/ 库 alarm 表 status='active' 的告警（当前为离线导入的历史快照；
           接上运行时告警通道 C3 后即反映实时告警，本模块不用改）

为什么独立成一个进程、而不是塞进 ems_supervisor：
  · supervisor 只认进程存活，不碰 SQLite / systemd / GPIO —— 职责单一；
  · 指示灯要同时看「运行时 + 平台层」两侧，独立进程两边都能看，耦合最低；
  · 独立 systemd 单元，挂了不影响守护主链，重启也不拖累 EMS。

命令：
    python panel_led.py --db /opt/ems/14/data/ems.db run
    python panel_led.py --db /opt/ems/14/data/ems.db once     # 判定一次并打印（测试用）
    python panel_led.py --check                               # 只探测 LED 路径，不循环

LED 路径默认创龙 TL3562（实测 gpio-6=led1 / gpio-110=led2），可用 --led1/--led2 覆盖。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import time

LED1_DEFAULT = "/sys/class/leds/led1/brightness"
LED2_DEFAULT = "/sys/class/leds/led2/brightness"
SERVICES = ["ems_site", "ems-platform"]      # led2 绑定的两个 systemd 单元


def _default_db() -> str:
    """led1 告警源库的默认路径。

    对齐 OTA 阶段 0：平台层库随 EMS_DATA_DIR 外置，这里默认值跟过去，避免
    数据外置后告警灯还读旧库（读旧库不报错，是静默失败）；不设 EMS_DATA_DIR
    时保持旧默认 /opt/ems/14/data/ems.db（现场实测部署根 = /opt/ems）。
    """
    data_dir = os.environ.get("EMS_DATA_DIR")
    if data_dir:
        return os.path.join(data_dir, "ems.db")
    return "/opt/ems/14/data/ems.db"


# ---------------------------------------------------------------------
# LED 底层：写 /sys/class/leds/<name>/brightness
# ---------------------------------------------------------------------
def led_write(path: str, on: bool) -> bool:
    """把 brightness 写成 255/0。路径不存在或不可写返回 False（不抛）。"""
    try:
        with open(path, "w") as f:
            f.write("255" if on else "0")
        return True
    except (OSError, PermissionError):
        return False


def led_probe(path: str) -> str:
    """探测一个 LED 路径是否可写（返回 ok/fail + 说明）。"""
    if not os.path.exists(path):
        return f"missing ({path})"
    if not led_write(path, False):
        return f"not-writable ({path})"
    return "ok"


# ---------------------------------------------------------------------
# 状态源
# ---------------------------------------------------------------------
def service_states() -> list[tuple[str, bool]]:
    """两个 systemd 单元是否 active（systemctl is-active 逐项查）。"""
    out = []
    for svc in SERVICES:
        try:
            r = subprocess.run(["systemctl", "is-active", svc],
                               capture_output=True, timeout=5)
            out.append((svc, r.stdout.decode().strip() == "active"))
        except (OSError, subprocess.TimeoutExpired):
            out.append((svc, False))
    return out


def alarm_state(db_path: str, scenario: str = "live") -> tuple[int, bool]:
    """返回 (active 告警数, 是否存在 FAULT/EMERGENCY 级)。

    ★ 只查 live 场景（scenario_id='live'）—— 面板灯是「现场当前状态」指示灯，
      反映的是**实时**告警，不是离线仿真回放的历史快照。离线导入的 normal/fault/
      stress 场景告警是「仿真已结束的档案」，不该点亮现场灯。
      接上运行时告警通道（任务 C3）后，实时 SET/CLEAR 就写进 live 场景，本函数不用改。
    """
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM alarm WHERE status = 'active' AND scenario_id = ?",
                (scenario,)).fetchone()[0]
            hi = conn.execute(
                "SELECT COUNT(*) FROM alarm WHERE status = 'active' "
                "AND level IN ('FAULT','EMERGENCY') AND scenario_id = ?",
                (scenario,)).fetchone()[0]
            return int(n), bool(hi)
        finally:
            conn.close()
    except sqlite3.Error:
        return 0, False


# ---------------------------------------------------------------------
# 判定：把状态源折成三态 LED 期望值
# ---------------------------------------------------------------------
# LED 期望：0=灭 1=常亮 2=慢闪(1Hz) 3=快闪(5Hz)
OFF, ON, SLOW, FAST = 0, 1, 2, 3


def decide(led2_path: str, db_path: str) -> tuple[int, int, dict]:
    """判定 led1/led2 的期望态，附带诊断信息。"""
    # led2 ← 服务健康
    svcs = service_states()
    ok_n = sum(1 for _, a in svcs if a)
    if ok_n == len(svcs):
        led2 = ON
    elif ok_n == 0:
        led2 = OFF
    else:
        led2 = SLOW

    # led1 ← 告警
    active_n, has_hi = alarm_state(db_path)
    if has_hi:
        led1 = FAST
    elif active_n > 0:
        led1 = ON
    else:
        led1 = OFF

    diag = {"services": {s: a for s, a in svcs},
            "alarm_active": active_n, "alarm_high": has_hi}
    return led1, led2, diag


# ---------------------------------------------------------------------
# 主循环：期望态 + 相位 → 实际 brightness
# ---------------------------------------------------------------------
def run_loop(led1_path: str, led2_path: str, db_path: str,
             decide_s: float = 2.0, tick_s: float = 0.25) -> None:
    led1, led2, diag = decide(led1_path, db_path)
    last_decide = time.monotonic()
    phase = 0

    while True:
        now = time.monotonic()
        # 慢判定：每 decide_s 秒重读一次状态源
        if now - last_decide >= decide_s:
            led1, led2, diag = decide(led1_path, db_path)
            last_decide = now

        # 快相位：tick 里按期望态 + 时间相位算 on/off
        phase += 1
        led_write(led1_path, _on_for(led1, now))
        led_write(led2_path, _on_for(led2, now))
        time.sleep(tick_s)


def _on_for(state: int, now: float) -> bool:
    """把期望态 + 墙钟时间折成瞬时 on/off（慢闪 1Hz、快闪 5Hz）。"""
    if state == OFF:
        return False
    if state == ON:
        return True
    hz = 1.0 if state == SLOW else 5.0
    half = 0.5 / hz
    return (now % (2 * half)) < half


# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="19/ 面板指示灯驱动")
    ap.add_argument("--db", default=_default_db(),
                    help="14/ 平台库路径（led1 告警源；默认受 EMS_DATA_DIR 影响）")
    ap.add_argument("--led1", default=LED1_DEFAULT)
    ap.add_argument("--led2", default=LED2_DEFAULT)
    ap.add_argument("--once", action="store_true",
                    help="判定一次并打印，然后退出（测试用）")
    ap.add_argument("--check", action="store_true",
                    help="只探测 LED 路径与服务，不循环")
    args = ap.parse_args(argv)

    if args.check:
        print(f"led1: {led_probe(args.led1)}")
        print(f"led2: {led_probe(args.led2)}")
        for svc, a in service_states():
            print(f"service {svc}: {'active' if a else 'NOT active'}")
        return 0

    if args.once:
        led1, led2, diag = decide(args.led1, args.db)
        print(f"led1(告警) -> {['灭','常亮','慢闪','快闪'][led1]}"
              f"  active={diag['alarm_active']} high={diag['alarm_high']}")
        print(f"led2(数据) -> {['灭','常亮','慢闪','快闪'][led2]}"
              f"  services={diag['services']}")
        # 一次实际点亮，证明 GPIO 真能驱动
        led_write(args.led1, led1 in (ON, FAST))
        led_write(args.led2, led2 in (ON, SLOW, FAST))
        return 0

    # run 模式
    try:
        sys.stdout.reconfigure(line_buffering=True, errors="replace")
    except (AttributeError, ValueError):
        pass
    print("[panel_led] 启动：led1=%s led2=%s db=%s" % (args.led1, args.led2, args.db))
    run_loop(args.led1, args.led2, args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
