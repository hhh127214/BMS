# -*- coding: utf-8 -*-
"""14/ — 多设备（v1.6）单元测试：落盘契约 + 目标规划 + 状态视图

为什么单独一份而不塞进 selftest.py：
  · selftest 已经在 1272 条断言上，这一批是**新契约**（`<设备号>.conn`、
    多目标规划、每台状态视图），单独一份能单独跑、单独判红；
  · 端到端（真替身、真进程）由 14/scripts/test_multi_device_live.py 覆盖，
    本文件只测**不依赖网络**的判定逻辑。

判据：只看 PASS=/FAIL= 汇总行，不看注释里的数字。
"""
import os
import shutil
import sys
import tempfile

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


def main():
    tmp = tempfile.mkdtemp(prefix="ems14_multi_")
    os.environ["EMS_POINT_MAP_DIR"] = os.path.join(tmp, "point-map")
    os.makedirs(os.environ["EMS_POINT_MAP_DIR"], exist_ok=True)

    import emsdb
    import pointmap
    import connconf
    import engine

    mapdir = pointmap.map_dir()
    baseline = os.path.join(ROOT, "13", "docs", "point_map_template.csv")

    # =================================================================
    print("\n[M1] 落盘契约：save_for_device 写 <设备号>.conn")
    # =================================================================
    conn = emsdb.init_db(os.path.join(tmp, "t.db"))
    base_conn = {
        "device_id": "DEV-A", "protocol": "modbus_tcp", "source_kind": "real",
        "host": "192.168.1.11", "port": 502, "unit_id": 1,
        "poll_period_ms": 100, "timeout_ms": 1000, "auto_reconnect": 1,
        "enabled": 1,
    }
    saved = connconf.save_for_device("DEV-A", base_conn)
    pa = connconf.conn_path_for("DEV-A")
    ok(os.path.isfile(pa), "写出了 DEV-A.conn")
    ok(os.path.basename(pa) == "DEV-A.conn", "文件名就是 <设备号>.conn")
    back = connconf.load_file(pa)
    ok(back.get("device_id") == "DEV-A", "文件内 device_id 与文件名一致")
    ok(back.get("host") == "192.168.1.11", "host 原样落盘")
    ok(os.path.isfile(connconf.conn_path()), "同时写了主表快照 active.conn")
    ok(saved.get("primary") is True, "save_for_device 报告已写主表快照")

    # 设备号不一致必须拒（否则文件名与内容两个真相源会分叉）
    try:
        connconf.save_for_device("DEV-X", base_conn)
        ok(False, "设备号不一致应被拒绝")
    except connconf.ConnConfError:
        ok(True, "设备号与文件名不一致 → 硬失败")

    # =================================================================
    print("\n[M2] 删除：只删同 id 的主表快照")
    # =================================================================
    connconf.save_for_device("DEV-B", dict(base_conn, device_id="DEV-B",
                                           host="192.168.1.12"))
    ok(os.path.isfile(connconf.conn_path_for("DEV-B")), "DEV-B.conn 存在")
    prim = connconf.load_file(connconf.conn_path())
    ok(prim.get("device_id") == "DEV-B", "主表快照现在指向 DEV-B（最后保存的那台）")

    connconf.remove_for_device("DEV-A")
    ok(not os.path.isfile(connconf.conn_path_for("DEV-A")), "DEV-A.conn 已删")
    ok(os.path.isfile(connconf.conn_path()),
       "主表快照指向 DEV-B → 删 DEV-A 时**不动**它")

    connconf.remove_for_device("DEV-B")
    ok(not os.path.isfile(connconf.conn_path_for("DEV-B")), "DEV-B.conn 已删")
    ok(not os.path.isfile(connconf.conn_path()),
       "主表快照指向 DEV-B → 一并删掉（否则端侧还去连已清空的旧地址）")

    # =================================================================
    print("\n[M3] 目标规划：按台账逐台起，缺文件的不静默")
    # =================================================================
    for did, host in (("DEV-A", "192.168.1.11"), ("DEV-B", "192.168.1.12")):
        conn.execute(
            "INSERT OR REPLACE INTO device(device_id, device_type, manufacturer,"
            " model, status) VALUES(?,?,?,?,?)",
            (did, "METER", "Test", "X1", "offline"))
        conn.execute(
            "INSERT OR REPLACE INTO device_conn(device_id, protocol, source_kind,"
            " host, port, unit_id, poll_period_ms, timeout_ms, auto_reconnect,"
            " enabled) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (did, "modbus_tcp", "real", host, 502, 1, 100, 1000, 1, 1))
        shutil.copyfile(baseline, pointmap.device_path(did))
        connconf.save_for_device(did, dict(base_conn, device_id=did, host=host))
    conn.commit()

    targets, skipped = engine.LIVE._enabled_targets(conn, "real", None, False)
    ok(len(targets) == 2, f"两台都进了目标列表（实得 {len(targets)}）")
    ids = sorted(t["device_id"] for t in targets)
    ok(ids == ["DEV-A", "DEV-B"], f"设备号齐全且有序：{ids}")
    ok(skipped == [], f"没有跳过项（实得 {skipped}）")
    scen = {t["device_id"]: t["scenario_id"] for t in targets}
    ok(scen["DEV-A"] == "live", "第一台是主目标，进站级场景 live")
    ok(scen["DEV-B"] == "live:DEV-B", "其余台各入各的场景（live:<设备号>）")
    ok(all(os.path.basename(t["conn_path"]) == f"{t['device_id']}.conn"
           for t in targets), "每台带自己的 <设备号>.conn")
    ok(all(os.path.basename(t["map_path"]) == f"{t['device_id']}.csv"
           for t in targets), "每台带自己的 <设备号>.csv")
    ok(sum(1 for t in targets if t["primary"]) == 1,
       "只有一台是主目标（实时库镜像只写一份）")

    # 缺一台的点表 → 跳过并给原因
    os.unlink(pointmap.device_path("DEV-B"))
    targets2, skipped2 = engine.LIVE._enabled_targets(conn, "real", None, False)
    ok(len(targets2) == 1 and targets2[0]["device_id"] == "DEV-A",
       "缺点表的那台被跳过")
    ok(any("DEV-B" in s and "点表" in s for s in skipped2),
       f"跳过原因指名 DEV-B 缺点表：{skipped2}")

    # 未启用的不出现在目标里
    conn.execute("UPDATE device_conn SET enabled = 0 WHERE device_id = 'DEV-A'")
    conn.commit()
    targets3, _ = engine.LIVE._enabled_targets(conn, "real", None, False)
    ok(all(t["device_id"] != "DEV-A" for t in targets3),
       "enabled=0 的设备不会被拉起")

    # =================================================================
    print("\n[M4] 状态视图：每台一行，在线/离线分开报")
    # =================================================================
    class _FakeProc:
        pid = 4242

        def poll(self):
            return None

    class _DeadProc:
        pid = 4243

        def poll(self):
            return 4

    engine.LIVE.targets = [
        {"device_id": "DEV-A", "csv_path": "a.csv", "rows": 10,
         "scenario_id": "live", "primary": True, "proc": _FakeProc(),
         "error": ""},
        {"device_id": "DEV-B", "csv_path": "b.csv", "rows": 0,
         "scenario_id": "live:DEV-B", "primary": False, "proc": _DeadProc(),
         "error": "进程已退出（exit=4）"},
    ]
    engine.LIVE.proc = engine.LIVE.targets[0]["proc"]
    snap = engine.LIVE.snapshot(conn)
    ok(snap["target_count"] == 2, "snapshot 报出台数 2")
    ok(snap["targets_online"] == 1, "在线数是 1（另一台已退出）")
    b = [x for x in snap["targets"] if x["device_id"] == "DEV-B"][0]
    ok(b["online"] is False and "exit=4" in b["error"],
       "离线那台带着原因（不是只少一行数据）")
    a = [x for x in snap["targets"] if x["device_id"] == "DEV-A"][0]
    ok(a["online"] is True and a["rows"] == 10, "在线那台报自己的行数")
    engine.LIVE.targets = []
    engine.LIVE.proc = None

    # ---------------- 站级汇聚：谁镜像、谁当 P_LOAD 的写入者 ----------------
    #   v1.14。两条形态的判据只有一条：主目标的点表里有没有 MEAS.P_LOAD。
    #   这里只测**不依赖网络与进程**的决策逻辑（真拉起由 live 脚本覆盖）。
    def _write_map(path, names):
        with open(path, "w", encoding="utf-8") as f:
            f.write("name,table,address,encoding,word_order,scale,writable\n")
            for i, n in enumerate(names):
                f.write("%s,IR,%d,f32,low,0,ro\n" % (n, 100 + i))
        return path

    full = os.path.join(tmp, "full.csv")
    shutil.copyfile(os.path.join(ROOT, "13", "docs", "point_map_template.csv"), full)
    pcs = _write_map(os.path.join(tmp, "pcs.csv"), ["MEAS.P_BAT", "MEAS.SOC"])
    meter = _write_map(os.path.join(tmp, "meter.csv"), ["MEAS.P_GRID", "MEAS.P_PV"])
    meter_nopv = _write_map(os.path.join(tmp, "meter_nopv.csv"), ["MEAS.P_GRID"])

    def _t(did, mp, primary):
        return {"device_id": did, "map_path": mp, "primary": primary,
                "conn_path": "", "host": "127.0.0.1", "port": 1502, "unit": 1,
                "csv_path": os.path.join(tmp, did + ".csv")}

    def _plan(ts, sid="real"):
        for x in ts:
            x.pop("aggregate", None)
            x.pop("no_pv", None)
            x.pop("mirror", None)
        engine.LiveEngine._apply_station_aggregation(ts, sid)
        return ts

    src = {"exe": "main_field.exe", "control": True}

    # ① 整站表（老部署）：只主目标镜像，不做汇聚
    ts = _plan([_t("A", full, True), _t("B", full, False)])
    ok(ts[0]["mirror"] is True and ts[1]["mirror"] is False,
       "整站表：只主目标镜像（老行为逐字节不变）")
    ok(not ts[0].get("aggregate"), "整站表：不做站级汇聚（它自己带 P_LOAD）")

    # ② 设备表：每台都镜像 + 主目标兼汇聚
    ts = _plan([_t("A", pcs, True), _t("B", meter, False)])
    ok(ts[0]["mirror"] is True and ts[1]["mirror"] is True,
       "设备表：每台都镜像（掩码保证只写自己那份）")
    ok(ts[0].get("aggregate") is True and not ts[1].get("aggregate"),
       "设备表：只有主目标兼站级汇聚")
    ok(ts[0].get("no_pv") is False, "组里有 P_PV → 不带 --agg-no-pv")

    # ③ 整组都没有 P_PV（纯 IDC）→ --agg-no-pv
    ts = _plan([_t("A", pcs, True), _t("B", meter_nopv, False)])
    ok(ts[0].get("aggregate") is True and ts[0].get("no_pv") is True,
       "组里没有 P_PV → 汇聚带 --agg-no-pv（否则永远等一个不存在的点）")

    # ④ 单台：凑不出三项求和，不做汇聚（但主目标照旧镜像）
    ts = _plan([_t("A", pcs, True)])
    ok(not ts[0].get("aggregate"), "只有一台：不做汇聚（P_GRID/P_PV 没有来源）")
    ok(ts[0]["mirror"] is True, "只有一台：镜像照旧")

    # ⑤ 命令行真的带上了（决策要落到参数上，否则等于没算）
    ts = _plan([_t("A", pcs, True), _t("B", meter_nopv, False)])
    cmd0 = engine.LiveEngine._build_cmd("real", src, ts[0], 0.1, 100, 1000)
    cmd1 = engine.LiveEngine._build_cmd("real", src, ts[1], 0.1, 100, 1000)
    ok("--aggregate-station" in cmd0 and "--agg-no-pv" in cmd0,
       "主目标的命令行带 --aggregate-station --agg-no-pv")
    ok("--aggregate-station" not in cmd1, "其余台不带 --aggregate-station")
    ok(cmd0.count("--mirror-rtdb") == 1 and cmd1.count("--mirror-rtdb") == 1,
       "两台都带 --mirror-rtdb（且各一次）")

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nPASS={_PASS}  FAIL={_FAIL}")
    return 0 if _FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
