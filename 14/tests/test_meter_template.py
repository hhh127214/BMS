# -*- coding: utf-8 -*-
"""14/ — 厂家型号模板库单元测试（v1.10，需求②）

覆盖：建/读/改/删、重复与覆盖、点表校验（缺行/改名必须拒）、
      make_id 归一化、按模板建台（点表一次性带出 + 落盘）。

判据只看 PASS=/FAIL= 汇总行。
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
    tmp = tempfile.mkdtemp(prefix="ems14_tpl_")
    os.environ["EMS_POINT_MAP_DIR"] = os.path.join(tmp, "point-map")
    os.makedirs(os.environ["EMS_POINT_MAP_DIR"], exist_ok=True)

    import emsdb
    import pointmap
    import metertpl
    import api

    conn = emsdb.init_db(os.path.join(tmp, "t.db"))
    base_rows = pointmap.normalize(pointmap.read_baseline())
    ok(len(base_rows) == 32, f"基线点表 32 行（实得 {len(base_rows)}）")

    def tpl_body(**kw):
        b = {"vendor": "SDM", "model": "DTSD1352",
             "meter_type": "三相四线多功能表",
             "protocol": "modbus_tcp", "default_port": 502, "default_unit": 1,
             "source": "SDM_DTSD1352.pdf p.12-14",
             "points": [dict(r, table=r["table"]) for r in base_rows]}
        b.update(kw)
        return b

    # ---------------- T1 建 ----------------
    print("\n[T1] 建模板")
    t = metertpl.create(conn, tpl_body(), "tester")
    ok(t["template_id"] == "sdm_dtsd1352", f"id 归一化：{t['template_id']}")
    ok(len(t["points"]) == 32, "模板带 32 行点表")
    ok(t["point_count"] == 32, "point_count 缓存与真表一致")
    ok(t["points"][0]["name"] == "MEAS.P_LOAD", "第一行是 MEAS.P_LOAD")
    ok(t["source"].startswith("SDM_DTSD1352.pdf"),
       "来源可追溯（手册文件名 + 页码）")

    # 中文厂家名会被整段剥成空 —— 此时绝不能只留型号，否则不同厂家的同型号撞号。
    # 撞号的后果不是"多个 409"这么轻：走覆盖路径时会把别人的模板顶掉。
    id_a = metertpl.make_id("示例电气", "DTSD1352")
    id_b = metertpl.make_id("另一电气", "DTSD1352")
    ok(id_a != id_b, f"中文厂家同型号不撞号（{id_a} vs {id_b}）")
    ok(id_a.endswith("dtsd1352"), f"仍保留可读的型号段（{id_a}）")
    ok(metertpl.make_id("示例电气", "DTSD1352") == id_a, "同一厂家型号 id 稳定")

    # ---------------- T2 重复与覆盖 ----------------
    print("\n[T2] 重复与覆盖")
    try:
        metertpl.create(conn, tpl_body(), "tester")
        ok(False, "同厂家同型号重复建应被拒")
    except metertpl.MeterTplError as e:
        ok(e.status == 409, f"重复建 → 409（实得 {e.status}）")
    t2 = metertpl.create(conn, tpl_body(note="覆盖版"), "tester", replace=True)
    ok(t2["note"] == "覆盖版", "显式覆盖生效")
    ok(emsdb.query_value(conn, "SELECT COUNT(*) FROM meter_template", (), 0) == 1,
       "覆盖没有多出一行")

    # ---------------- T3 点表校验 ----------------
    print("\n[T3] 点表校验：缺行（现允许）/ 改名 / 值域")
    # ★ v1.12：缺行**不再被拒** —— 设备表允许子集（PCS 19 行、电表 3 行都合法）。
    #   这条改成验"能存，且如实只存 31 行（不悄悄补成 32）"。
    #   model 换一个，否则先撞"同厂家同型号已存在"的重复检查。
    bad = tpl_body(template_id="sdm_bad1", model="DTSD1352-B")
    bad["points"] = bad["points"][:-1]
    tbad = metertpl.create(conn, bad, "tester")
    ok(len(tbad["points"]) == 31,
       f"缺行被接受，如实存 31 行（实得 {len(tbad['points'])}）")
    metertpl.delete(conn, "sdm_bad1")   # T4 假设"库里只有 1 份"，把这条清掉

    bad2 = tpl_body(template_id="sdm_bad2")
    bad2["points"] = [dict(r) for r in base_rows]
    bad2["points"][0]["name"] = "A相电压"      # 厂家寄存器名不是我们的点名
    try:
        metertpl.create(conn, bad2, "tester")
        ok(False, "点名不符的模板应被拒")
    except metertpl.MeterTplError:
        ok(True, "点名不符被拒（我们的点名才是定位键）")

    bad3 = tpl_body(template_id="sdm_bad3")
    bad3["points"] = [dict(r) for r in base_rows]
    bad3["points"][4]["scale"] = 0            # u16 的 scale 必须 > 0
    try:
        metertpl.create(conn, bad3, "tester")
        ok(False, "u16 scale=0 应被拒")
    except metertpl.MeterTplError:
        ok(True, "u16 scale=0 被拒（物理值 = 原始值/scale，0 会除零）")

    # ---------------- T4 读 / 改 / 删 ----------------
    print("\n[T4] 读 / 改 / 删")
    lst = metertpl.list_all(conn)
    ok(len(lst) == 1, "列表只有 1 份")
    ok(lst[0].get("point_rows") == 32 and "points" not in lst[0],
       "列表只给行数 point_rows，不带点表数组")
    t3 = metertpl.update(conn, "sdm_dtsd1352", {"model": "DTSD1352-C"}, "tester")
    ok(t3["model"] == "DTSD1352-C", "改型号生效")
    ok(len(t3["points"]) == 32, "改元信息不影响点表")
    info = metertpl.delete(conn, "sdm_dtsd1352")
    ok(info["deleted"] == "sdm_dtsd1352", "删模板返回摘要")
    ok(emsdb.query_value(conn, "SELECT COUNT(*) FROM meter_template", (), 0) == 0,
       "模板已删")
    ok(emsdb.query_value(conn, "SELECT COUNT(*) FROM meter_template_point", (), 0) == 0,
       "点表行一并删（不留孤儿）")

    # ---------------- T5 按模板建台 ----------------
    print("\n[T5] 选型号建台：点表一次性带出")
    metertpl.create(conn, tpl_body(), "tester")
    code, out = api.h_device_create(
        conn, {}, {"device_id": "DEV-METER-01", "device_type": "METER",
                   "template_id": "sdm_dtsd1352", "location": "1#并网点"},
        {"username": "tester"}, {})
    ok(code == 201, f"建台返回 201（实得 {code}）")
    n = emsdb.query_value(
        conn, "SELECT COUNT(*) FROM device_point_map WHERE device_id = ?",
        ("DEV-METER-01",), 0)
    ok(n == 32, f"device_point_map 带出 32 行（实得 {n}）")
    ok(os.path.isfile(pointmap.device_path("DEV-METER-01")),
       "点表文件 <设备号>.csv 已落盘（13/ 启动要读它）")
    d = emsdb.query_one(conn, "SELECT * FROM device WHERE device_id = ?",
                        ("DEV-METER-01",))
    ok(d["manufacturer"] == "SDM" and d["model"] == "DTSD1352",
       "台账的厂家/型号由模板补上（选型号就是这台是这款）")
    c = emsdb.query_one(conn, "SELECT * FROM device_conn WHERE device_id = ?",
                        ("DEV-METER-01",))
    ok(int(c["default_port"] if "default_port" in c else c["port"]) == 502,
       "接入参数带出模板默认端口")
    ok(int(c["enabled"]) == 0, "新台默认未启用（填好 IP 再启用）")

    # 第二台选同一模板 → 点表逐行相同（同型号多台共用一份定义）
    api.h_device_create(
        conn, {}, {"device_id": "DEV-METER-02", "device_type": "METER",
                   "template_id": "sdm_dtsd1352"},
        {"username": "tester"}, {})
    r1 = emsdb.query(conn, "SELECT * FROM device_point_map WHERE device_id = ?"
                            " ORDER BY idx", ("DEV-METER-01",))
    r2 = emsdb.query(conn, "SELECT * FROM device_point_map WHERE device_id = ?"
                            " ORDER BY idx", ("DEV-METER-02",))
    strip = lambda rows: [{k: v for k, v in r.items() if k != "device_id"}
                          for r in rows]
    ok(strip(r1) == strip(r2), "同型号两台的点表逐行相同（共用一份定义）")

    # 不选模板的建台：行为不变（不写点表）
    code3, _ = api.h_device_create(
        conn, {}, {"device_id": "DEV-LEGACY", "device_type": "PCS"},
        {"username": "tester"}, {})
    n3 = emsdb.query_value(
        conn, "SELECT COUNT(*) FROM device_point_map WHERE device_id = ?",
        ("DEV-LEGACY",), 0)
    ok(code3 == 201 and n3 == 0, "不选模板的建台保持原行为（不带点表）")

    # 模板不存在 → 建台必须失败且不留台账
    try:
        api.h_device_create(
            conn, {}, {"device_id": "DEV-BAD", "device_type": "METER",
                       "template_id": "no_such_tpl"}, {"username": "tester"}, {})
        ok(False, "模板不存在应建台失败")
    except api.ApiError as e:
        ok(e.status == 404, f"模板不存在 → 404（实得 {e.status}）")
    ok(emsdb.query_one(conn, "SELECT 1 FROM device WHERE device_id = ?",
                       ("DEV-BAD",)) is None, "失败后没有留下半个台账")

    # ---------------- T6 角色分档：稀疏档模板（v1.11，路线1） ----------------
    print("\n[T6] 稀疏档模板：只含该角色手册真有的点，按 idx 归位")
    ok(t["role"] == "station", "存量模板默认 station（向后兼容）")
    for role in metertpl.ROLES:
        ok(role in metertpl.ROLE_LABELS, f"角色 {role} 有中文标签")

    # 造一份电表档：只取基线的 idx 0(P_LOAD)、4(P_GRID 实际是 idx5?按下标取)、27(METER_COMM_OK)
    def sparse_body(tid, model, role, idxs):
        pts = []
        for k in idxs:
            r = dict(base_rows[k])
            r["table"] = r["table"]
            r["idx"] = k                      # 稀疏档必带基线索引
            pts.append(r)
        return {"template_id": tid, "vendor": "SFERE", "model": model,
                "role": role, "protocol": "modbus_tcp",
                "default_port": 502, "default_unit": 1, "points": pts}

    meter = metertpl.create(conn, sparse_body(
        "sfere_ps19_m", "PS19", "meter", [0, 5, 27]), "tester")
    ok(meter["role"] == "meter", "档模板 role=meter 落库")
    ok(len(meter["points"]) == 3, "稀疏档只有 3 行（不硬凑 32）")
    ok([p["idx"] for p in meter["points"]] == [0, 5, 27],
       "稀疏档 idx 是基线索引、跳着存")
    ok(meter["points"][1]["name"] == base_rows[5]["name"],
       "idx=5 的点名逐字等于基线（不是按行序重排）")

    # 稀疏档的三类非法输入
    bad_idx = sparse_body("sfere_bad_idx", "BAD1", "meter", [0])
    bad_idx["points"][0]["idx"] = 99
    try:
        metertpl.create(conn, bad_idx, "tester")
        ok(False, "idx 越界应被拒")
    except metertpl.MeterTplError:
        ok(True, "idx 越界被拒（基线只有 0..31）")

    bad_name = sparse_body("sfere_bad_name", "BAD2", "meter", [8])
    bad_name["points"][0]["name"] = "A相电压"
    try:
        metertpl.create(conn, bad_name, "tester")
        ok(False, "稀疏档点名不符应被拒")
    except metertpl.MeterTplError:
        ok(True, "稀疏档点名逐字对齐基线（厂家名不冒充定位键）")

    bad_role = sparse_body("sfere_bad_role", "BAD3", "unknown", [0])
    try:
        metertpl.create(conn, bad_role, "tester")
        ok(False, "未知角色应被拒")
    except metertpl.MeterTplError:
        ok(True, "未知角色被拒（不知道按完整表还是稀疏档校验）")

    # ★ v1.12 契约变更：稀疏档**可以**直接建台了。
    #   以前卡在这里是因为 13/ 的 validate_map() 硬锁 32 行（行序即索引）；
    #   v1.12 改成按点名寻址、允许表只覆盖部分点，这个限制的根因没了。
    #   现在验的是"能建台，且设备拿到的就是它自己那几行"（不是被补成 32 行）。
    before = emsdb.query_value(conn, "SELECT COUNT(*) FROM device", (), 0)
    api.h_device_create(
        conn, {}, {"device_id": "DEV-SPARSE", "device_type": "METER",
                   "template_id": "sfere_ps19_m"}, {"username": "tester"}, {})
    ok(emsdb.query_value(conn, "SELECT COUNT(*) FROM device", (), 0) == before + 1,
       "稀疏档建台成功（台账多一台）")
    sparse_rows = metertpl.points_for_device(conn, "sfere_ps19_m")
    ok(len(sparse_rows) == 3,
       f"建台只带模板自己的 3 行，不补成 32 行（实得 {len(sparse_rows)}）")
    ok(all(r["name"] in pointmap.baseline_names() for r in sparse_rows),
       "带出的点名逐字等于基线（否则端侧按名字查不到索引）")

    # ---------------- T7 拼装：多档按 idx 合并成 32 行站级视图 ----------------
    print("\n[T7] assemble：拼装站级视图，冲突/未接入如实标注")
    pcs = metertpl.create(conn, sparse_body(
        "huawei_pcs_m", "LUNA2000", "pcs", [3, 8, 9]), "tester")  # P_BAT/SOC/SOH
    view = metertpl.assemble(conn, ["sfere_ps19_m", "huawei_pcs_m"])
    ok(view["total"] == 32 and len(view["rows"]) == 32,
       "拼装视图固定 32 行、顺序即 idx")
    ok(view["provided"] == 6 and view["missing"] == 26,
       f"覆盖 6 点、未接入 26 点（实得 {view['provided']}/{view['missing']}）")
    missing = [r for r in view["rows"] if not r["provided"]]
    ok(all(r["address"] is None for r in missing),
       "未接入的行地址留 None，不补 0（0 是合法 Modbus 地址）")
    ok(all(r["name"] == base_rows[r["idx"]]["name"] for r in view["rows"]),
       "视图每行点名逐字等于基线")
    ok(next(r for r in view["rows"] if r["idx"] == 8)["source_template"]
       == "huawei_pcs_m", "idx=8 归 PCS 档（按 idx 归位，不按模板顺序）")

    # 同一 idx 被两份模板占据 → 冲突硬失败
    dup = metertpl.create(conn, sparse_body(
        "sungrow_inv_m", "SG", "inverter", [8]), "tester")   # 与 pcs 的 idx=8 撞
    view2 = metertpl.assemble(conn, ["huawei_pcs_m", "sungrow_inv_m"])
    ok(len(view2["conflicts"]) == 1 and view2["conflicts"][0]["idx"] == 8,
       "同一 idx 两份声明 → 冲突被识别（不静默取其一）")
    try:
        code, out = api.h_meter_templates_assemble(
            conn, {}, {"template_ids": ["huawei_pcs_m", "sungrow_inv_m"]},
            {"username": "tester"}, {})
        ok(code == 200, "API 拼装也返回视图（冲突在视图里标注，供前端显示）")
    except api.ApiError:
        ok(False, "拼装 API 不应因冲突抛异常（冲突是视图字段，不是 500）")

    # 不存在的模板 → 404
    try:
        metertpl.assemble(conn, ["sfere_ps19_m", "no_such"])
        ok(False, "拼装含不存在模板应失败")
    except metertpl.MeterTplError as e:
        ok(e.status == 404, f"拼装缺模板 → 404（实得 {e.status}）")

    # ---------------- T7 批量套模板（同型号多台实例化） ----------------
    print("\n[T7] 批量套模板：一款型号一次落到多台")
    for did in ("DEV-PCS-A", "DEV-PCS-B"):
        api.h_device_create(conn, {}, {"device_id": did, "device_type": "METER"},
                            {"username": "tester"}, {})
    n_expect = len(metertpl.points_for_device(conn, "sfere_ps19_m"))
    act = pointmap.active_path()
    if os.path.isfile(act):
        os.remove(act)

    code_b, out_b = api.h_template_apply_batch(
        conn, {}, {"device_ids": ["DEV-PCS-A", "DEV-PCS-B", "DEV-NO-SUCH"]},
        {"username": "tester"}, {"template_id": "sfere_ps19_m"})
    ok(code_b == 200 and len(out_b["applied"]) == 2 and len(out_b["failed"]) == 1,
       f"2 台成功 + 1 台不存在被逐台记账（实得 "
       f"{len(out_b['applied'])}/{len(out_b['failed'])}）")
    ok(out_b["failed"][0]["status"] == 404,
       "打错设备号 → 逐台 404，不把已成功的台一起回滚")
    for did in ("DEV-PCS-A", "DEV-PCS-B"):
        n = emsdb.query_value(conn, "SELECT COUNT(*) FROM device_point_map"
                                    " WHERE device_id = ?", (did,), 0)
        ok(n == n_expect, f"{did} 点表 {n_expect} 行（实得 {n}）")
        ok(os.path.isfile(pointmap.device_path(did)),
           f"{did} 的 <设备号>.csv 已落盘（端侧逐台读它）")
    ok(not os.path.isfile(act),
       "多台批量**不写** active.csv（写谁都会让它变成「最后一台」）")
    ok(out_b["active_written"] is False, "响应里明说 active.csv 没写")

    # 单台批量 → 仍写 active.csv（单设备部署的回落表靠它）
    api.h_template_apply_batch(conn, {}, {"device_ids": ["DEV-PCS-A"]},
                               {"username": "tester"},
                               {"template_id": "sfere_ps19_m"})
    ok(os.path.isfile(act), "单台批量写 active.csv")

    # 重复设备号必须拒（同一台套两次 = 白写一遍库）
    try:
        api.h_template_apply_batch(conn, {}, {"device_ids": ["DEV-PCS-A", "DEV-PCS-A"]},
                                   {"username": "tester"},
                                   {"template_id": "sfere_ps19_m"})
        ok(False, "重复设备号应被拒")
    except api.ApiError as e:
        ok(e.status == 400, f"重复设备号 → 400（实得 {e.status}）")

    # 点表 GET 必须带回**基线词表**（前端拿它判点名合法性）。
    # 判据用的是 3 行稀疏表：词表若跟着 rows 走，这里只有 3 个点，
    # 导入 19 行 PCS 表时前端就会把合法点名判成"不在表里"。
    code_pm, pm_out = api.h_point_map(conn, {}, {}, {"username": "tester"},
                                      {"device_id": "DEV-SPARSE"})
    vocab = pm_out.get("vocabulary") or []
    ok(code_pm == 200 and len(vocab) == 64,
       f"点表 GET 带回词表 64 个（基线 32 + UDEF 32，实得 {len(vocab)}）")
    ok("MEAS.P_BAT" in vocab,
       "词表是基线全集，不是本表现有行（3 行表里也能判 19 行表点名合法）")
    ok("UDEF.01" in vocab and "UDEF.32" in vocab,
       "词表含 UDEF 开放槽（设备表可以绑诊断量）")
    ok("UDEF.33" not in vocab and "EXT.P_SETPOINT" not in vocab,
       "词表不含 UDEF.33（没有那个槽）也不含 EXT（外部设定没有寄存器可绑）")

    # ---------------- T8 32 位整型（i32 / u32） ----------------
    # 华为 PCS 32080 有功功率是 I32、阳光电量累计是 U32。以前只认
    # f32/u16/i16/bit，现场只能拿 f32 硬读 —— 电量会丢精度（24 位尾数）。
    print("\n[T8] 32 位整型编码")
    for raw, want in (("I32", "i32"), ("DINT", "i32"), ("S32", "i32"),
                      ("UDINT", "u32"), ("DWORD", "u32"), ("REAL", "f32")):
        ok(pointmap.norm_encoding(raw) == want, f"编码别名 {raw} → {want}")

    ok(pointmap.reg_width("i32") == 2 and pointmap.reg_width("u32") == 2
       and pointmap.reg_width("f32") == 2
       and pointmap.reg_width("u16") == 1 and pointmap.reg_width("bit") == 1,
       "分块宽度：32 位宽(f32/i32/u32)=2，u16/i16=1，bit 也计 1")

    i32_rows = [
        {"name": "MEAS.P_BAT", "table": "IR", "address": 10, "encoding": "i32",
         "word_order": "low", "scale": 1000.0, "writable": False, "unit": "kW", "note": ""},
        {"name": "MEAS.P_GRID", "table": "IR", "address": 14, "encoding": "u32",
         "word_order": "high", "scale": 100.0, "writable": False, "unit": "kW", "note": ""},
        {"name": "MEAS.SOC", "table": "IR", "address": 18, "encoding": "u16",
         "word_order": "high", "scale": 10000.0, "writable": False, "unit": "", "note": ""},
    ]
    norm = pointmap.normalize(i32_rows)
    ok(len(norm) == 3, f"i32/u32 表通过校验（3 行，实得 {len(norm)}）")
    blks = pointmap.derive_blocks(norm)
    # i32(10..11) / u32(14..15) / u16(18) 都在 IR、间隙小 → 合并成 IR[10..18]
    ok(len(blks) == 1 and blks[0]["start"] == 10 and blks[0]["count"] == 9,
       f"分块把 i32/u32 算成 2 寄存器宽（{blks}）")

    # scale=0 的 i32 必须被拒（换算除零）。
    # ★ 走 validate() 而不是 normalize()：后者只做类型适配，
    #   业务校验全在 validate 里（14/ 的分工，与 13/ 的 validate_map 对应）。
    bad = [dict(r) for r in i32_rows]
    bad[0]["scale"] = 0.0
    try:
        pointmap.validate(pointmap.normalize(bad))
        ok(False, "i32 缩放为 0 应被拒")
    except pointmap.PointMapError as e:
        ok(e.status == 400 and "缩放" in e.message,
           "i32 缩放为 0 → 400，理由是缩放")

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nPASS={_PASS}  FAIL={_FAIL}")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
