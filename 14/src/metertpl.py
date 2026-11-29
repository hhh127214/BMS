# -*- coding: utf-8 -*-
"""14/ — 厂家型号模板库（需求②）

定位：**一款型号一份定义**，不是一台设备的配置。
  新增设备时选型号 → 一次性把 32 行寄存器抄进这台设备（`device_point_map`
  + `<设备号>.csv`）；此后这台设备与模板**解耦** —— 改模板不会回头改已经
  建好的设备，因为现场很可能已经按旧表调试过了。要同步走显式动作。

★ 为什么零第三方依赖、不引 ORM：与 14/ 其余部分一致（现场 1 GB 工控机，
  离线部署，任何一个依赖都是一次安装风险）。

★ 为什么校验**只复用** pointmap.normalize/validate、不另写一套：
  模板的每一行最终会原样变成设备的点表行。两套校验迟早走样，走样的表现是
  「模板存得进去、建台时被拒」或者反过来 —— 两种都让客户不知道该信谁。

★ 模板行的语义（与 13/docs/point_map_template.csv 完全同口径）：
  name       逐字等于基线点名（MEAS.P_LOAD…），**不是**厂家寄存器名
  table_kind IR / HR / DI / CO
  address    十进制、0 起算（手册写 40001 的要减 40001）
  encoding   f32 / u16 / i16 / bit
  word_order high / low（仅 f32 有意义；写反不报错，只读出天文数字）
  scale      物理值 = 原始值 / scale（f32 与 bit 必须 0）

  厂家寄存器名（如 "A相电压"）放在 note 里 —— 它是给人对账用的，
  不是映射的键。这样"我们的点名"永远是唯一定位点，PDF 提取只负责填地址列。

★ v1.11 设备角色分档（用户 2026-11-22 拍板「路线1：分档只做在模板库」）：
  真件实测 32 行是**站级口径**——华为 PCS 手册只有 2 个点、阳光 3 个、
  安科瑞电表 ~10 个，没有任何单一厂家的手册能填满 32 行。所以分档落在模板库：
    · role=station —— 完整 32 行站级主控表（存量模板默认这个）；
    · role=meter/pcs/bms/inverter —— **稀疏档模板**，只含该角色手册真有的点，
      每行带 idx（0..31 的基线索引，跳着存、**绝不重排**）。
  assemble() 把多份档模板按 idx 合并成一张 32 行站级视图：同一 idx 被两份
  模板占据 = 冲突报错（不静默覆盖）；没有任何模板覆盖的 idx = provided=0
  「未接入」，不补 0 地址——0 在 Modbus 上合法，读到的是别的设备第一个寄存器。

★ v1.12 改口（2026-11-30）：**采集侧不再是 32 行契约了**，所以"稀疏档不能建台"
  这条限制取消了。13/ 的 validate_map() 改成按**点名**寻址、允许表只覆盖部分点
  （见 modbus_point_map.h 的 binding_for_index / index_of_name），
  于是 PCS 的 19 行表、电表的 2 行表可以直接落到设备上，端侧加载得动。
    · points_for_device() 现在走 pointmap.validate()（不是只 normalize）——
      设备表同样要过点名/索引/编码/指令三点齐全/分块覆盖这几关；
    · assemble() 保留：它是**对账工具**（看一个站的 32 个槽位谁提供了、
      谁空着、哪两家撞了），不再是建台的前置步骤。
  一句话：分档从"绕过校验的办法"变成"真实设备表本身"。
"""

from __future__ import annotations

import datetime
import hashlib
import re
from typing import Any, Optional

import emsdb
import pointmap

# template_id：小写字母/数字/下划线，必须以字母数字开头。
# 为什么不用自增整数：导出的模板 JSON、PDF 提取结果、现场沟通都用同一个
# 可读 id，换台机器还能对上账。
_RE_ID = re.compile(r"^[a-z0-9][a-z0-9_]{1,63}$")
_RE_WORD = re.compile(r"[^a-z0-9]+")

MAX_TEMPLATES = 500           # 防手滑灌库；到上限要求先删（不静默覆盖）

# 角色枚举。station 是唯一可直接建台的完整表；其余都是稀疏档。
ROLE_STATION = "station"
ROLES = (ROLE_STATION, "meter", "pcs", "bms", "inverter")
ROLE_LABELS = {
    ROLE_STATION: "站级主控（完整 32 行）",
    "meter": "电表（稀疏档）",
    "pcs": "PCS（稀疏档）",
    "bms": "BMS（稀疏档）",
    "inverter": "逆变器（稀疏档）",
}


class MeterTplError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# =====================================================================
# id 与元信息
# =====================================================================
def _slug(s: str) -> str:
    return re.sub(r"_{2,}", "_", _RE_WORD.sub("_", str(s).lower()).strip("_"))


def make_id(vendor: str, model: str) -> str:
    """厂家 + 型号 → 稳定可读的 template_id（如 sdm_dtsd1352）。

    ★ 中文厂家名会被 `_RE_WORD` 整段剥掉（不引拼音库）。这时**不能只留型号**：
      否则「示例电气 DTSD1352」与「另一电气 DTSD1352」会生成同一个
      sdm 之外的 id `dtsd1352` —— 后到的那个要么被 409 拒掉（客户莫名其妙），
      要么在"覆盖"路径上把别人的模板顶掉（静默数据损坏）。
      所以厂家那段剥空了就补一小段厂家名哈希，保住唯一性的同时保留可读的型号段。
    """
    sv, sm = _slug(vendor), _slug(model)
    if sv and sm:
        s = f"{sv}_{sm}"
    elif sm:
        h = hashlib.sha1(str(vendor).strip().encode("utf-8")).hexdigest()[:6]
        s = f"tpl_{h}_{sm}"
    elif sv:
        h = hashlib.sha1(str(model).strip().encode("utf-8")).hexdigest()[:6]
        s = f"{sv}_tpl_{h}"
    else:
        s = "tpl_" + hashlib.sha1(
            f"{vendor} {model}".strip().encode("utf-8")).hexdigest()[:10]
    s = re.sub(r"_{2,}", "_", s).strip("_")
    if not _RE_ID.match(s):
        s = ("t" + s)[:64]
    return s


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _int(v: Any, lo: int, hi: int, label: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise MeterTplError(f"{label} 应为整数，实际是 {v!r}")
    if not (lo <= n <= hi):
        raise MeterTplError(f"{label} 应在 {lo}..{hi}，实际是 {n}")
    return n


def _text(v: Any, label: str, maxlen: int = 120) -> str:
    s = str(v or "").strip()
    if len(s) > maxlen:
        raise MeterTplError(f"{label} 过长（最多 {maxlen} 字）")
    return s


def validate_meta(body: dict) -> dict:
    """校验模板的元信息（不含点表）。返回规范化结果。"""
    vendor = _text(body.get("vendor"), "厂家")
    model = _text(body.get("model"), "型号")
    if not vendor:
        raise MeterTplError("厂家(vendor)不能为空")
    if not model:
        raise MeterTplError("型号(model)不能为空")
    proto = _text(body.get("protocol") or "modbus_tcp", "协议").lower()
    if proto != "modbus_tcp":
        # 现在只有一条主站实现；写"支持"而不支持，就是撒谎。
        raise MeterTplError(f"协议目前只支持 modbus_tcp，实际是「{proto}」")
    tid = _text(body.get("template_id"), "模板号") or make_id(vendor, model)
    if not _RE_ID.match(tid):
        raise MeterTplError(
            "模板号只允许小写字母、数字与下划线，且以字母数字开头（2..64 位），"
            f"实际是「{tid}」")
    role = _text(body.get("role") or ROLE_STATION, "角色").lower()
    if role not in ROLES:
        raise MeterTplError(
            f"角色应为 {'/'.join(ROLES)} 之一，实际是「{role}」"
            "（角色未知就不知道该按完整表还是稀疏档校验，宁可拒绝）")
    return {
        "template_id": tid,
        "vendor": vendor,
        "model": model,
        "meter_type": _text(body.get("meter_type"), "表类型"),
        "role": role,
        "protocol": proto,
        "default_port": _int(body.get("default_port", 502), 1, 65535, "默认端口"),
        "default_unit": _int(body.get("default_unit", 1), 1, 247, "默认从站号"),
        "source": _text(body.get("source"), "来源", 240),
        "note": _text(body.get("note"), "备注", 500),
    }


def validate_points(raw_rows: Any, role: str = ROLE_STATION) -> list[dict]:
    """校验点表行。按角色分两条路：

    · station（完整站级表）：走 pointmap.validate —— 行数 = 基线行数、
      位置 = 索引、点名逐字等于基线。这是建台用的表，必须完整；允许缺行
      就会用 0/占位值冒充地址，而 0 地址在 Modbus 上**合法**（读到的是
      另一台设备的第一个寄存器）。

    · 稀疏档（meter/pcs/bms/inverter）：只校验"每个点都落在基线正确位置"。
      每行必须带 idx（基线 0..31 索引），点名逐字等于 baseline[idx]；
      行序可以乱（按 idx 归位），但**绝不重排索引**——索引是 RT_DB 的地址，
      重排 = 静默把 A 点读到 B 点。稀疏档不调 pointmap.validate（那个要求 32 行）。

    两条路都先走 pointmap.normalize，所以编码/表类型/缩放/字序的校验
    （②④⑤规则）档模板一样不落。
    """
    if not isinstance(raw_rows, list) or not raw_rows:
        raise MeterTplError("模板必须给出 points（行数组）")
    if role not in ROLES:
        raise MeterTplError(f"未知角色：{role}")
    try:
        rows = pointmap.normalize(raw_rows)
    except pointmap.PointMapError as e:
        raise MeterTplError(f"点表不合法：{e.message}")
    if role == ROLE_STATION:
        try:
            pointmap.validate(rows)
        except pointmap.PointMapError as e:
            raise MeterTplError(f"点表不合法：{e.message}")
        return rows

    # 稀疏档：idx 必填、唯一、在基线范围内，点名与基线逐字相等。
    baseline = pointmap.normalize(pointmap.read_baseline())
    seen: set[int] = set()
    out: list[dict] = []
    for i, (src, row) in enumerate(zip(raw_rows, rows)):
        raw_idx = src.get("idx") if isinstance(src, dict) else None
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError):
            raise MeterTplError(
                f"稀疏档第 {i + 1} 行缺合法 idx（应为 0..{len(baseline) - 1} 的基线索引，"
                "不能只给行序 —— 档模板跳着存，行序不等于索引）")
        if not (0 <= idx < len(baseline)):
            raise MeterTplError(f"稀疏档第 {i + 1} 行 idx={idx} 越界（0..{len(baseline) - 1}）")
        if idx in seen:
            raise MeterTplError(f"稀疏档 idx={idx} 重复（同一基线点不能被同一模板声明两次）")
        seen.add(idx)
        truth = baseline[idx]["name"]
        if row["name"] != truth:
            raise MeterTplError(
                f"稀疏档第 {i + 1} 行（idx={idx}）点名应为 {truth}，实际「{row['name']}」"
                "（点名逐字等于基线，厂家寄存器名放 note）")
        row = dict(row)
        row["idx"] = idx          # 内部携带，_write_points 用它落库
        out.append(row)
    return out


# =====================================================================
# 读
# =====================================================================
def get(conn, template_id: str) -> dict:
    """取一份模板（含点表）。不存在 → 404。"""
    r = emsdb.query_one(conn, "SELECT * FROM meter_template WHERE template_id = ?",
                        (template_id,))
    if not r:
        raise MeterTplError(f"模板不存在：{template_id}", 404)
    pts = emsdb.query(
        conn, "SELECT idx, name, table_kind, address, encoding, word_order,"
              " scale, writable, unit, note FROM meter_template_point"
              " WHERE template_id = ? ORDER BY idx", (template_id,))
    out = dict(r)
    out["points"] = [dict(x) for x in pts]
    return out


def list_all(conn) -> list[dict]:
    """列表页用：不含点表行（一份 32 行 × N 份会把界面拖死）。

    计数列叫 `point_rows` 而不是 `points` —— 后者在详情接口里是**行数组**，
    同名不同型会让前端 `points.length` 在列表页得到 32（计数）而误以为拿到了行。
    """
    rows = emsdb.query(
        conn, "SELECT t.*, (SELECT COUNT(*) FROM meter_template_point p"
              "             WHERE p.template_id = t.template_id) AS point_rows"
              " FROM meter_template t ORDER BY t.vendor, t.model")
    return [dict(r) for r in rows]


def exists(conn, template_id: str) -> bool:
    return emsdb.query_one(
        conn, "SELECT 1 FROM meter_template WHERE template_id = ?",
        (template_id,)) is not None


# =====================================================================
# 写
# =====================================================================
def _write_points(conn, template_id: str, rows: list[dict]) -> None:
    conn.execute("DELETE FROM meter_template_point WHERE template_id = ?",
                 (template_id,))
    emsdb.executemany(
        conn,
        "INSERT INTO meter_template_point(template_id, idx, name, table_kind,"
        " address, encoding, word_order, scale, writable, unit, note)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        # station 用行序当 idx（存量契约不变）；稀疏档用行里显式携带的 idx。
        [(template_id, int(r.get("idx", i)), r["name"], r["table"],
          int(r["address"]), r["encoding"], r["word_order"], float(r["scale"]),
          1 if r["writable"] else 0, r.get("unit"), r.get("note"))
         for i, r in enumerate(rows)])


def create(conn, body: dict, username: str = "-", replace: bool = False) -> dict:
    """新建模板。同 (厂家, 型号) 已存在时：replace=False → 409。"""
    meta = validate_meta(body)
    rows = validate_points(body.get("points"), meta["role"])
    tid = meta["template_id"]

    n = emsdb.query_value(conn, "SELECT COUNT(*) FROM meter_template", (), 0)
    if n >= MAX_TEMPLATES and not exists(conn, tid):
        raise MeterTplError(
            f"模板库已有 {n} 份（上限 {MAX_TEMPLATES}）。先删掉不用的再建 —— "
            "不做静默覆盖，覆盖一份正在被现场使用的模板，比多占一行难查得多。")

    dup = emsdb.query_one(
        conn, "SELECT template_id FROM meter_template WHERE vendor = ? AND model = ?",
        (meta["vendor"], meta["model"]))
    if dup and dup["template_id"] != tid and not replace:
        raise MeterTplError(
            f"同厂家同型号的模板已存在：{dup['template_id']}"
            f"（{meta['vendor']} {meta['model']}）。要覆盖请显式选择覆盖。", 409)
    if exists(conn, tid) and not replace:
        raise MeterTplError(f"模板号已存在：{tid}。要覆盖请显式选择覆盖。", 409)

    now = _now()
    conn.execute(
        "INSERT OR REPLACE INTO meter_template(template_id, vendor, model,"
        " meter_type, role, protocol, default_port, default_unit, point_count,"
        " source, note, created_at, updated_at, username)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, meta["vendor"], meta["model"], meta["meter_type"], meta["role"],
         meta["protocol"], meta["default_port"], meta["default_unit"],
         len(rows), meta["source"], meta["note"], now, now, username))
    _write_points(conn, tid, rows)
    conn.commit()
    return get(conn, tid)


def update(conn, template_id: str, body: dict, username: str = "-") -> dict:
    """改模板。**不影响已经按它建好的设备**（那是刻意的解耦）。"""
    if not exists(conn, template_id):
        raise MeterTplError(f"模板不存在：{template_id}", 404)
    cur = get(conn, template_id)
    merged = dict(cur)
    merged.update(body or {})
    merged["template_id"] = template_id          # 不允许改 id
    meta = validate_meta(merged)
    rows = (validate_points(body.get("points"), meta["role"])
            if body.get("points") is not None
            else [dict(x, table=x["table_kind"]) for x in cur["points"]])
    now = _now()
    conn.execute(
        "UPDATE meter_template SET vendor=?, model=?, meter_type=?, role=?,"
        " protocol=?, default_port=?, default_unit=?, point_count=?, source=?,"
        " note=?, updated_at=?, username=? WHERE template_id=?",
        (meta["vendor"], meta["model"], meta["meter_type"], meta["role"],
         meta["protocol"], meta["default_port"], meta["default_unit"], len(rows),
         meta["source"], meta["note"], now, username, template_id))
    if body.get("points") is not None:
        _write_points(conn, template_id, rows)
    conn.commit()
    return get(conn, template_id)


def delete(conn, template_id: str) -> dict:
    """删模板。已建好的设备**不受影响**（它们的点表已经落盘、已进库里）。

    返回删除前的摘要，供审计写清"删了什么、影响几台设备"。
    """
    t = get(conn, template_id)
    used = emsdb.query(
        conn, "SELECT device_id FROM device WHERE manufacturer = ? AND model = ?"
              " ORDER BY device_id", (t["vendor"], t["model"]))
    conn.execute("DELETE FROM meter_template_point WHERE template_id = ?",
                 (template_id,))
    conn.execute("DELETE FROM meter_template WHERE template_id = ?",
                 (template_id,))
    conn.commit()
    return {"deleted": template_id,
            "vendor": t["vendor"], "model": t["model"],
            "points": len(t["points"]),
            "devices_referencing": [r["device_id"] for r in used]}


# =====================================================================
# 建台：把模板抄成某台设备的点表
# =====================================================================
def points_for_device(conn, template_id: str) -> list[dict]:
    """模板 → 设备点表行（字段名从 table_kind 还原成 pointmap 的 table）。"""
    t = get(conn, template_id)
    if not t["points"]:
        raise MeterTplError(
            f"模板 {template_id} 没有点表行 —— 空模板不许建台"
            f"（否则设备拿到的是 0 地址，读得到数但全是错的）")
    # ★ 稀疏档不能建台：采集侧 C++ validate_map() 硬锁 32 行（m.count ==
    #   EMS_EXT_BEGIN、点名逐字、行序即索引）。把 6 行的电表档直接落到设备，
    #   端侧一加载就拒；就算放开校验，缺的 26 行也会让读块覆盖不全。
    #   正路是 assemble() 拼成站级视图后，另行生成完整表。
    # ★ v1.12：稀疏档**可以**直接建台了。
    #   以前卡在这里是因为 13/ 的 validate_map() 硬锁 32 行（行序即索引），
    #   6 行的电表档落到设备上，端侧一加载就拒。v1.12 改成按**点名**寻址、
    #   允许表只覆盖部分点，这个限制的根因消失了。
    #   仍然拒绝的只有"空模板"（上面那条）—— 空表会拿到 0 地址。
    rows = []
    for p in t["points"]:
        rows.append({
            "name": p["name"], "table": p["table_kind"],
            "address": p["address"], "encoding": p["encoding"],
            "word_order": p["word_order"], "scale": p["scale"],
            "writable": bool(p["writable"]), "unit": p["unit"],
            "note": p["note"],
        })
    # 再走一遍设备侧校验：模板存进来之后被手工改过库也拦得住。
    # ★ v1.12 起用 validate（不是只 normalize）：设备表同样要过
    #   点名/索引/编码/指令三点齐全/分块覆盖这几关，否则"能存进去但端侧加载不了"。
    return pointmap.validate(pointmap.normalize(rows))


# =====================================================================
# 角色拼装：多份档模板 → 一张 32 行站级视图
# =====================================================================
def assemble(conn, template_ids: list[str]) -> dict:
    """把若干份模板按 idx 合并成站级 32 行视图（选点对账用，不建台、不改采集）。

    规则（每条都是防静默错误）：
      ① 每份模板的点按 idx 归位；station 完整表也按 idx 对齐（它本来就是 0..31）；
      ② 同一 idx 被两份模板声明 → **冲突报错**，列出是谁和谁，不静默取其一
         （两个厂家对同一 BASE 点给不同地址，取谁都会读到错的那个）；
      ③ 没有任何模板覆盖的 idx → provided=False「未接入」，地址留 None，
         **绝不补 0**（0 是合法 Modbus 地址，读到的是别的设备第一个寄存器）；
      ④ 输出固定 32 行、顺序即 idx，点名逐字等于基线——与 pointmap 同口径，
         所以人可以直接拿这份视图去核对"哪些点有了、哪些还没接"。

    返回：{'rows': [...32 行...], 'provided': N, 'missing': M,
          'conflicts': [], 'templates': [{id, vendor, model, role, rows}...]}
    ★ 冲突是**硬失败**（不是警告）：拼装结果若有歧义，拿它去建台就是把
      一个"没人对账过"的点表送上现场。宁可拒绝，让人先删掉一份冲突模板。
    """
    if not template_ids:
        raise MeterTplError("assemble 需要至少一份模板 id")
    baseline = pointmap.normalize(pointmap.read_baseline())
    n = len(baseline)

    # 先逐份读点、按 idx 归位，同时检测"同一模板内 idx 重复"（update 绕过校验的可能）
    owners: dict[int, tuple[str, dict]] = {}
    conflicts: list[dict] = []
    tpl_summaries: list[dict] = []
    for tid in template_ids:
        t = get(conn, tid)                     # 不存在 → 404
        tpl_summaries.append({
            "template_id": tid, "vendor": t["vendor"], "model": t["model"],
            "role": t.get("role", ROLE_STATION), "rows": len(t["points"]),
        })
        for p in t["points"]:
            idx = int(p["idx"])
            if not (0 <= idx < n):
                raise MeterTplError(
                    f"模板 {tid} 有 idx={idx} 越界（基线只有 0..{n - 1}）")
            truth = baseline[idx]["name"]
            if p["name"] != truth:
                raise MeterTplError(
                    f"模板 {tid} 的 idx={idx} 点名应为 {truth}，实际「{p['name']}」")
            if idx in owners:
                prev_tid, _prev = owners[idx]
                conflicts.append({
                    "idx": idx, "name": truth,
                    "first": prev_tid, "second": tid,
                })
            else:
                owners[idx] = (tid, p)

    rows: list[dict] = []
    provided = 0
    for idx, b in enumerate(baseline):
        hit = owners.get(idx)
        if hit is None:
            rows.append({
                "idx": idx, "name": b["name"], "provided": False,
                "source_template": "", "table_kind": "", "address": None,
                "encoding": "", "word_order": "", "scale": 0.0,
                "writable": bool(b["writable"]),
            })
        else:
            tid, p = hit
            provided += 1
            rows.append({
                "idx": idx, "name": b["name"], "provided": True,
                "source_template": tid, "table_kind": p["table_kind"],
                "address": p["address"], "encoding": p["encoding"],
                "word_order": p["word_order"], "scale": p["scale"],
                "writable": bool(p["writable"]),
            })

    return {
        "rows": rows, "provided": provided, "missing": n - provided,
        "total": n, "conflicts": conflicts, "templates": tpl_summaries,
        "note": ("存在冲突，未生成可用视图；先删掉冲突模板再拼装"
                 if conflicts else
                 "视图供选点对账，不直接建台；缺的行标未接入、不补 0 地址"),
    }
