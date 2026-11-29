# -*- coding: utf-8 -*-
"""多设备实采验证（14/scripts，可重复跑；不并入产品主流程）。

验证三件事：
  T1 两台设备各连各的：两个 main_field 进程分别连各自的替身，各自写出实录
  T2 数据不串：A 的 P_load_kW 与 B 的不同（替身工况不同），证明没读到同一份
  T3 停一台不影响另一台：kill 掉 B 的替身后，B 停止增长而 A 继续增长，
     A 的采集进程仍存活（不是整链退出）

判据只认实测数字，不认"应该能跑"。
B 自己的进程退出（rc=4）是 07 的刻意语义（连续 3 拍读不到就退出，绝不写
0 值假行）；退出后的自动重启由 14/src/engine.py 的 _try_restart 负责。
"""
import csv
import os
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BUILD = os.path.join(ROOT, "14", "build")
PY = sys.executable
FIELD = os.path.join(ROOT, "07", "build", "main_field.exe")
SLAVE = os.path.join(ROOT, "13", "sim", "modbus_slave.py")
BASELINE = os.path.join(ROOT, "13", "docs", "point_map_template.csv")
TMP = os.path.join(BUILD, "multi-live")
RESULT = os.path.join(BUILD, "multi_live_result.txt")

out_lines = []


def log(s):
    out_lines.append(str(s))
    print(s)


def wait_port(port, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.3)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.15)
    return False


def rows_of(path):
    if not os.path.exists(path):
        return 0, {}
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        rd = list(csv.DictReader(f))
    return len(rd), (rd[-1] if rd else {})


def make_conn(path, did, port):
    body = (
        "# test conn\r\n"
        "format=ems-device-conn/1\r\n"
        f"device_id={did}\r\n"
        "protocol=modbus_tcp\r\n"
        "source_kind=real\r\n"
        "host=127.0.0.1\r\n"
        f"port={port}\r\n"
        "unit_id=1\r\n"
        "sim_host=127.0.0.1\r\n"
        "sim_port=1502\r\n"
        "poll_period_ms=100\r\n"
        "timeout_ms=800\r\n"
        "auto_reconnect=1\r\n"
        "enabled=1\r\n"
    )
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(body)


def main():
    os.makedirs(BUILD, exist_ok=True)
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP)

    devs = [("DEV-A", 15031, "10.0", "0.0"), ("DEV-B", 15032, "77.0", "0.0")]
    slaves, fields = [], []
    try:
        for did, port, load, pv in devs:
            shutil.copyfile(BASELINE, os.path.join(TMP, f"{did}.csv"))
            make_conn(os.path.join(TMP, f"{did}.conn"), did, port)

        for did, port, load, pv in devs:
            p = subprocess.Popen(
                [PY, SLAVE, "--port", str(port), "--load", load, "--pv", pv],
                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            slaves.append(p)
        for did, port, load, pv in devs:
            if not wait_port(port):
                log(f"[FAIL] 替身端口 {port} 没起来")
                return 1
        log("[OK] 两台替身已监听 15031/15032")

        # ---- 段1：两台各采 30 拍 ----
        recs = {}
        for did, port, load, pv in devs:
            rec = os.path.join(TMP, f"{did}.rec.csv")
            recs[did] = rec
            p = subprocess.Popen(
                [FIELD, "--device", "modbus",
                 "--conn", os.path.join(TMP, f"{did}.conn"),
                 "--map", os.path.join(TMP, f"{did}.csv"),
                 "--record", rec, "--steps", "30", "--dt", "0.1"],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            fields.append((did, p))
        for did, p in fields:
            try:
                p.wait(timeout=40)
            except subprocess.TimeoutExpired:
                p.kill()
                log(f"[FAIL] {did} 采集进程 40 s 未结束")
        for did, p in fields:
            if p.returncode != 0:
                tail = (p.stdout.read() or b"").decode("utf-8", "replace")[-1200:]
                log(f"[FAIL] {did} 采集退出码 {p.returncode}\n{tail}")
        fields = []

        na, ra = rows_of(recs["DEV-A"])
        nb, rb = rows_of(recs["DEV-B"])
        log(f"T1 A行数={na} B行数={nb}")
        if na < 20 or nb < 20:
            log("[FAIL] T1 有设备没采到数据（期望各 >= 20 行）")
            return 1
        log("[OK] T1 两台都在采")

        la = ra.get("P_load_kW")
        lb = rb.get("P_load_kW")
        log(f"T2 A.P_load_kW={la} B.P_load_kW={lb}")
        try:
            diff = abs(float(la) - float(lb))
        except (TypeError, ValueError):
            diff = -1
        if diff <= 1.0:
            log("[FAIL] T2 两台读数几乎相同 —— 很可能读到了同一份点表/同一台替身")
            return 1
        log(f"[OK] T2 两台读数不同（差 {diff:.2f} kW），数据没有串台")

        # ---- 段2：长跑中停一台 ----
        long_recs = {}
        run = []
        for did, port, load, pv in devs:
            rec = os.path.join(TMP, f"{did}.long.csv")
            long_recs[did] = rec
            p = subprocess.Popen(
                [FIELD, "--device", "modbus",
                 "--conn", os.path.join(TMP, f"{did}.conn"),
                 "--map", os.path.join(TMP, f"{did}.csv"),
                 "--record", rec, "--steps", "120", "--dt", "0.1"],
                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            run.append((did, p))
        time.sleep(3.0)
        n_a1, _ = rows_of(long_recs["DEV-A"])
        n_b1, _ = rows_of(long_recs["DEV-B"])
        slaves[1].terminate()
        try:
            slaves[1].wait(timeout=5)
        except subprocess.TimeoutExpired:
            slaves[1].kill()
        time.sleep(4.0)
        n_a2, _ = rows_of(long_recs["DEV-A"])
        n_b2, _ = rows_of(long_recs["DEV-B"])
        a_alive = run[0][1].poll() is None
        b_alive = run[1][1].poll() is None
        b_rc = run[1][1].returncode
        log(f"T3 停 B 前 A={n_a1} B={n_b1}；停后 4 s A={n_a2} B={n_b2}")
        log(f"T3 采集进程存活 A={a_alive} B={b_alive}（B 退出码={b_rc}）")
        for did, p in run:
            if p.poll() is None:
                p.kill()
            try:
                p.wait(timeout=5)
            except Exception:
                pass
        ok3 = (n_a2 > n_a1 + 3) and (n_b2 <= n_b1 + 1) and a_alive
        if not ok3:
            log("[FAIL] T3 停一台后另一台没有继续采，或 A 被连带退出")
            return 1
        log(f"[OK] T3 停掉 B 的替身后：A 继续增长（{n_a1}→{n_a2}），"
            f"B 停止增长（{n_b1}→{n_b2}），A 进程存活")
        log("ALL PASS")
        return 0
    finally:
        for _, p in fields:
            if p.poll() is None:
                p.kill()
        for p in slaves:
            if p.poll() is None:
                p.kill()


if __name__ == "__main__":
    rc = main()
    with open(RESULT, "w", encoding="utf-8") as f:
        f.write("\n".join(out_lines) + f"\nRC={rc}\n")
    sys.exit(rc)
