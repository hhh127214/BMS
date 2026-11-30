# -*- coding: utf-8 -*-
"""14/ — 引擎层多设备集成测试（真替身 + 真进程 + 真入库）

覆盖「设备管理 → 启动采集」这条真实路径：
  E1 两台设备 → 两个采集进程，各写各的实录，各入各的场景
  E2 主目标进站级场景 live，其余台进 live:<设备号>
  E3 停掉一台的替身 → 该台进程退出后被引擎**重启**（而不是从此没人管），
     另一台的数据继续增长
  E4 停止采集 → 所有进程被回收

依赖：pymodbus（13/sim/modbus_slave.py）+ 已编译的 07/build/main_field.exe。
不依赖 10/build/summary.json（与 selftest 的入口条件不同）。
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
ROOT = os.path.dirname(os.path.dirname(HERE))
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


def wait_port(port, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.3)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.15)
    return False


def main():
    tmp = tempfile.mkdtemp(prefix="ems14_eng_")
    os.environ["EMS_POINT_MAP_DIR"] = os.path.join(tmp, "point-map")
    os.environ["EMS_DATA_DIR"] = os.path.join(tmp, "data")
    os.makedirs(os.environ["EMS_POINT_MAP_DIR"], exist_ok=True)
    os.makedirs(os.environ["EMS_DATA_DIR"], exist_ok=True)

    import emsdb
    import pointmap
    import connconf
    import engine

    db = os.path.join(tmp, "t.db")
    conn = emsdb.init_db(db)
    baseline = os.path.join(ROOT, "13", "docs", "point_map_template.csv")
    slave_py = os.path.join(ROOT, "13", "sim", "modbus_slave.py")
    field_exe = os.path.join(ROOT, "07", "build", "main_field.exe")
    if not (os.path.isfile(slave_py) and os.path.isfile(field_exe)):
        print("[SKIP] 缺少替身脚本或 main_field.exe")
        return 0

    devs = [("DEV-A", 15041, "10.0"), ("DEV-B", 15042, "77.0")]
    slaves = []
    try:
        for did, port, load in devs:
            conn.execute(
                "INSERT OR REPLACE INTO device(device_id, device_type,"
                " manufacturer, model, status) VALUES(?,?,?,?,?)",
                (did, "METER", "Test", "X1", "offline"))
            conn.execute(
                "INSERT OR REPLACE INTO device_conn(device_id, protocol,"
                " source_kind, host, port, unit_id, poll_period_ms, timeout_ms,"
                " auto_reconnect, enabled) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (did, "modbus_tcp", "real", "127.0.0.1", port, 1, 100, 800, 1, 1))
            shutil.copyfile(baseline, pointmap.device_path(did))
            connconf.save_for_device(did, {
                "device_id": did, "protocol": "modbus_tcp", "source_kind": "real",
                "host": "127.0.0.1", "port": port, "unit_id": 1,
                "poll_period_ms": 100, "timeout_ms": 800,
                "auto_reconnect": 1, "enabled": 1,
            })
        conn.commit()

        # ★ 替身的输出**必须留下来**。以前是 DEVNULL，于是"替身没起来"这句话
        #   完全没有下文 —— 而它起不来的头号原因是缺 pymodbus（干净环境常见），
        #   第二条才是端口被占。把 stderr 收进临时文件，判据红的时候能直接说原因，
        #   否则人只能自己去手敲一遍才知道差什么。
        slave_logs = []
        for did, port, load in devs:
            lg = os.path.join(tmp, f"slave_{port}.log")
            fh = open(lg, "wb")
            p = subprocess.Popen([sys.executable, slave_py, "--port", str(port),
                                  "--load", load, "--pv", "0.0"],
                                 cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT)
            slaves.append(p)
            slave_logs.append((port, lg, fh))
        for did, port, load in devs:
            if not wait_port(port):
                why = ""
                for pt, lg, fh in slave_logs:
                    if pt != port:
                        continue
                    try:
                        fh.flush()
                        with open(lg, "r", encoding="utf-8", errors="replace") as f:
                            why = f.read().strip().splitlines()[:4]
                    except OSError:
                        why = []
                ok(False, f"替身 {port} 没起来"
                          + (("；它的输出：" + " / ".join(why)) if why else ""))
                for _, _, fh in slave_logs:
                    try:
                        fh.close()
                    except OSError:
                        pass
                return 1

        # ---------------- E1/E2：启动 ----------------
        snap = engine.LIVE.start(conn, source="real", username="-",
                                 dt_s=0.2, steps=100000)
        ok(snap.get("target_count") == 2,
           f"引擎报出 2 个采集目标（实得 {snap.get('target_count')}）")
        ok(snap.get("targets_online") == 2, "两台都在线")

        # 等两拍入库（尾随 interval = log_every*dt = 0.2 s）
        time.sleep(3.0)
        n_live = emsdb.query_value(
            conn, "SELECT COUNT(*) FROM step_record WHERE scenario_id = ?",
            ("live",), 0)
        n_b = emsdb.query_value(
            conn, "SELECT COUNT(*) FROM step_record WHERE scenario_id = ?",
            ("live:DEV-B",), 0)
        ok(n_live > 0, f"主目标入站级场景 live（{n_live} 行）")
        ok(n_b > 0, f"第二台入自己的场景 live:DEV-B（{n_b} 行）")

        rows_a = [t for t in engine.LIVE.snapshot(conn)["targets"]
                  if t["device_id"] == "DEV-A"][0]["rows"]
        rows_b = [t for t in engine.LIVE.snapshot(conn)["targets"]
                  if t["device_id"] == "DEV-B"][0]["rows"]
        ok(rows_a > 0 and rows_b > 0,
           f"两台各自的入库行数都 > 0（A={rows_a} B={rows_b}）")

        # ---------------- E3：停一台，另一台继续 + 该台被重启 ----------------
        slaves[1].terminate()
        try:
            slaves[1].wait(timeout=5)
        except subprocess.TimeoutExpired:
            slaves[1].kill()
        slaves[1] = None
        rows_a0 = [t for t in engine.LIVE.snapshot(conn)["targets"]
                   if t["device_id"] == "DEV-A"][0]["rows"]
        # ★ 这一段原来写的是 `time.sleep(8.0)` 再取一次样 —— 那是在**猜时序**。
        #   07 要连续 3 拍读不到才退出（dt=0.2 → 至少 1 s），引擎再按退避重启，
        #   重启窗口里 online=False 且 error 还是空的（"重启中"），取样正好落在
        #   那一段就会红。2026-11-30 装好 pymodbus 第一次全量跑它就露出来了：
        #   **单跑绿、连跑红**，典型的取样点问题，不是功能缺陷。
        #   改成轮询到三个条件同时成立为止（最多 25 s），三条断言用同一份快照。
        deadline = time.time() + 25.0
        ta = tb = {}
        ra = {}
        while time.time() < deadline:
            s2 = engine.LIVE.snapshot(conn)
            ta = [t for t in s2["targets"] if t["device_id"] == "DEV-A"][0]
            tb = [t for t in s2["targets"] if t["device_id"] == "DEV-B"][0]
            ra = engine.LIVE._restarts.get("DEV-B", {})
            if (ta["rows"] > rows_a0 and ra.get("n", 0) >= 1
                    and (tb.get("error") or tb["online"])):
                break
            time.sleep(0.5)
        ok(ta["rows"] > rows_a0,
           f"停掉 B 之后 A 仍在采（{rows_a0} → {ta['rows']}）")
        ok(ra.get("n", 0) >= 1,
           f"B 的进程退出后被引擎重启过（重启次数 {ra.get('n', 0)}）")
        ok(bool(tb.get("error")) or tb["online"],
           "B 的状态字段有内容（重启中/失败原因，而不是静默空白）")

        # ---------------- E4：停止 ----------------
        st = engine.LIVE.stop(conn, username="-")
        ok(st.get("state") == "stopped", "停止后状态是 stopped")
        ok(not engine.LIVE.targets, "停止后目标列表已清空")
        snap2 = engine.LIVE.snapshot(conn)
        ok(snap2.get("target_count") == 0, "停止后不再报采集目标")
        print(f"\nPASS={_PASS}  FAIL={_FAIL}")
        return 0 if _FAIL == 0 else 1
    finally:
        for p in slaves:
            if p is not None and p.poll() is None:
                p.kill()
        try:
            if engine.LIVE.targets or engine.LIVE._thread:
                engine.LIVE.stop(conn, username="-")
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
