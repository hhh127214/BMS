# -*- coding: utf-8 -*-
"""14/ — 策略与运维配置中心（schema v1.9）

依据《iSolarCloud 阳光云 O&M 用户手册》关联对照表可操作项整理落地的 12 项能力：
  可增加 7 项：① 通信异常处置档位 ② 故障确认闭环 ③ 告警规则配置化
               ④ 计划/模板编排 ⑤ 需量回看 ⑥ 秒级原始测点曲线 ⑦ 参数任务回执
  可修改 5 项：⑧ 分时电价模板 ⑨ 收益预期目标 ⑩ 调试档位
               ⑪ 策略变更回溯 ⑫ 升级前置条件门

★ 层位口径（必须如实标注，不许含糊）：
  本模块全部落在**平台层**（Python + SQLite）。07/ 的 0.1 s 实时循环与共享
  内存 RT_DB 之间没有配置下发通道（见 schema.sql 中 aux_point 的说明），
  因此「模板 / 档位」在平台侧可存可改可导出，但**不会自动改变实时控制结果**。
  每项都在 BINDINGS 里标明 runtime_bound 与接入点，前端逐项显示，不冒充已生效。

★ 静默失败防护：配置写库必须能读回；缺数据一律报错，不 0 填充冒充正常值。
"""

from __future__ import annotations

import datetime
import json
from typing import Any, Optional

import emsdb  # noqa: E402


class ConfigError(Exception):
    """可预期的配置错误，由 api.py 转成 400。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------
# 六类可编辑配置的元数据 —— 前端字段定义由这里下发，不在前端写死
# （与 accessconf 九步向导同一条纪律：同一份清单两处分头维护迟早不一致）
# ---------------------------------------------------------------------
def _f(key, label, type_, **kw):
    d = {"key": key, "label": label, "type": type_}
    d.update(kw)
    return d


KINDS: dict[str, dict] = {
    "fallback": {
        "table": "comm_fallback_policy", "pk": "policy_id",
        "label": "通信异常处置档位", "capability": "A1",
        "fields": [
            _f("policy_id", "档位 ID", "text", required=True),
            _f("name", "档位名称", "text", required=True),
            _f("trigger", "触发条件", "select",
               options=["uplink_lost", "device_lost", "both"], default="uplink_lost"),
            _f("action", "失联后动作", "select",
               options=["hold", "zero_power", "stop", "safe_plan"], default="hold"),
            _f("hold_value_kw", "保持功率 kW", "number", default=0),
            _f("enabled", "启用", "bool", default=1),
            _f("note", "备注", "text", default=""),
        ],
    },
    "alarm_rule": {
        "table": "alarm_rule", "pk": "rule_id",
        "label": "告警规则", "capability": "A3",
        "fields": [
            _f("rule_id", "规则 ID", "text", required=True),
            _f("level", "告警等级", "select",
               options=["INFO", "WARNING", "DERATED", "FAULT", "EMERGENCY"],
               default="WARNING"),
            _f("source", "来源", "text", default=""),
            _f("alarm_type", "告警类型", "text", default=""),
            _f("enabled", "启用", "bool", default=1),
            _f("notify_scope", "通知范围", "select",
               options=["none", "operator", "admin"], default="none"),
            _f("copy_from", "复制到站点", "text", default=""),
            _f("note", "备注", "text", default=""),
        ],
    },
    "schedule": {
        "table": "schedule_template", "pk": "tpl_id",
        "label": "充放电计划模板", "capability": "A4",
        "fields": [
            _f("tpl_id", "模板 ID", "text", required=True),
            _f("name", "模板名称", "text", required=True),
            _f("granularity_s", "时间带粒度 s", "number", default=1800),
            _f("slots", "时间带 JSON", "json", default=[]),
            _f("enabled", "启用", "bool", default=1),
            _f("note", "备注", "text", default=""),
        ],
    },
    "tou": {
        "table": "tou_tariff", "pk": "tpl_id",
        "label": "分时电价模板", "capability": "M1",
        "fields": [
            _f("tpl_id", "模板 ID", "text", required=True),
            _f("name", "模板名称", "text", required=True),
            _f("segments", "时段电价 JSON", "json", default=[]),
            _f("effective_date", "生效日期", "text", default=""),
            _f("enabled", "启用", "bool", default=1),
            _f("note", "备注", "text", default=""),
        ],
    },
    "param_task": {
        "table": "param_task", "pk": "task_id",
        "label": "参数任务与回读回执", "capability": "A7",
        "fields": [
            _f("task_id", "任务 ID", "text", required=True),
            _f("device_id", "设备 ID", "text", required=True),
            _f("param_name", "参数名", "text", required=True),
            _f("target_value", "目标值", "text", default=""),
            _f("status", "状态", "select",
               options=["pending", "sent", "acked", "timeout", "failed"],
               default="pending"),
            _f("timeout_s", "超时 s", "number", default=30),
            _f("readback_value", "回读值", "text", default=""),
            _f("note", "备注", "text", default=""),
        ],
    },
    "econ_target": {
        "table": "econ_target", "pk": "scenario_id",
        "label": "收益预期目标", "capability": "M2",
        "fields": [
            _f("scenario_id", "场景 ID", "text", required=True),
            _f("expected_benefit_cny", "预期净收益 元", "number", default=0),
            _f("expected_saving_pct", "预期节省 %", "number", default=0),
            _f("note", "备注", "text", default=""),
        ],
    },
}


# ---------------------------------------------------------------------
# 通用键值配置（调试档位 / 升级前置门 / 目标采样粒度 / 策略回溯开关）
# ---------------------------------------------------------------------
CONFIG_KEYS = {
    "command_exec_mode": ("dry_run", ["dry_run", "shadow"],
                          "指令执行档位：dry_run=只记录；shadow=加做影子演算与回执，仍不下发"),
    # ---- v1.13 下发通道闭合（影子验证模式）----
    # ★ accepted 恒 False 的诚实契约不变；这两个键只控制"是否真实发出命令做回执验证"。
    "command_dispatch_mode": ("off", ["off", "shadow"],
                              "下发验证档：off=不调用网关（默认）；shadow=真实发命令校验回执，"
                              "但仍标 accepted=false，不声称设备已执行"),
    "command_gateway_ext_mode": ("0", ["0", "1"],
                                 "声明上端网关是否以 --ext-rt-db 启动（1=真落点）；"
                                 "仅肯定确认无法区分落地/DRY-RUN，故需显式声明；"
                                 "默认 0=不声称落地"),
    # ---- v1.13 智算功率协同包三态 ----
    "compute_package_state": ("unconfigured", ["unconfigured", "configured", "verified"],
                              "智算功率协同包状态；未 verified 时包络只算不 applied"),
    "ota_min_soc_pct": ("20", None, "升级前置门：允许升级的最低电池 SOC（%）"),
    "ota_require_idle": ("1", ["0", "1"], "升级前置门：是否要求非运行态"),
    "target_sample_granularity_s": ("1", None, "目标原始采样粒度（秒）；实际粒度由数据算出，不按此伪造"),
    "audit_strategy_filter": ("1", ["0", "1"], "策略变更回溯是否默认只列策略相关动作"),
    # ---- v1.12 需求响应 VPP 场景包（阈值全部来自辽宁省虚拟电厂接入技术管理规范）----
    # ★ 这些值是**考核判据**，不是实时控制参数：07/ 的 0.1s 循环不读它们。
    "dr_response_limit_s": ("120", None, "响应时限（秒），规范要求 ≤120"),
    "dr_deviation_limit_pct": ("10", None, "15 分钟允许最大偏差（%），规范要求 ≤±10"),
    "dr_sample_interval_s": ("60", None, "采样间隔（秒），规范要求 1 次/分"),
    "dr_retention_days": ("1095", None, "数据留存天数，规范要求 3 年"),
    "dr_min_aggregate_mw": ("10", None, "聚合容量下限（MW），规范要求 ≥10"),
    "dr_min_regulation_mw": ("5", None, "调节容量下限（MW），规范要求 ≥5"),
    # ★ 三态：未 verified 时 settle() 的 passed 留 NULL，不判达标。
    "dr_package_state": ("unconfigured", ["unconfigured", "configured", "verified"],
                         "VPP 场景包状态：未配置/已配置/已验证；未验证不判考核达标"),
}

DEFAULT_CONFIG = {k: v[0] for k, v in CONFIG_KEYS.items()}


# ---------------------------------------------------------------------
# 12 项能力的清单与运行时绑定状态（前端逐项显示，不冒充已生效）
# ---------------------------------------------------------------------
CAPABILITIES = [
    ("A1", "增加", "通信异常后的业务层处置档位", "#78 异常处置", "fallback", False,
     "平台侧档位已可配置；07/ 实时链路层降级读 16/src/link_arbiter.h，跨进程下发未闭合"),
    ("A2", "增加", "故障确认闭环（ack / 处理意见 / 批量）", "#98 故障列表", "alarm_ack", True,
     "真实写 alarm.ack_* 列，平台内闭环"),
    ("A3", "增加", "告警规则配置化 + 复制到多站", "#131 智能告警分析设置", "alarm_rule", False,
     "平台侧规则已可配置；20/ 告警分级仍读代码常量，未接入规则表"),
    ("A4", "增加", "计划 / 模板编排层", "#54 配置分时功率模板", "schedule", False,
     "平台侧模板已可编辑；07/ CFG 区 14 点全是标量限值，无计划点"),
    ("A5", "增加", "需量回看（最大需量 + 热力图）", "#20 需量分析", "review_demand", True,
     "纯只读，从 energy_statistics / step_record 实算"),
    ("A6", "增加", "秒级原始测点曲线", "#121 秒级数据", "review_seconds", True,
     "纯只读；如实报实际粒度（10 s），不伪造秒级数据"),
    ("A7", "增加", "参数任务与回读值回执", "#116 整站参数", "param_task", False,
     "平台侧任务台账已可存；无真机执行器，回读值须现场回填"),
    ("M1", "修改", "分时电价：写死常量 → 可配模板", "#82 分时电价", "tou", False,
     "模板可编辑并可导出编译期常量头；实时循环已改为读该头文件，改电价需重新编译才生效"),
    ("M2", "修改", "收益偏差：无储能基线 → 预期目标", "#96 收益偏差分析", "econ_target", True,
     "纯只读回算；economics 已有 base 基线，本项补 target 与偏差"),
    ("M3", "修改", "调试模式：恒真不下发 → 可切换档位", "#80 整站参数", "config", True,
     "真实影响 /api/control/command；任何档位都不假装下发成功（accepted 恒 False）"),
    ("M4", "修改", "策略变更回溯：审计流水 → 按策略筛选", "答辩卡 Q3 A 档", "review_audit", True,
     "纯只读，从 audit_log 按动作筛选"),
    ("M5", "修改", "升级前置门：事后回滚 → 事前条件检查", "#118 设备升级", "config", False,
     "22/ota.py prepare 已接入前置条件门（真实拦截）；平台侧可导出规则文件，不影响实时控制"),
]

BINDINGS = {c[4]: {"runtime_bound": c[5], "note": c[6]} for c in CAPABILITIES}


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------
def config_get(conn, key: str, default: Optional[str] = None) -> str:
    """读单个配置。表不存在（未初始化的老库）时退回默认值，不抛 500。"""
    if default is None:
        default = DEFAULT_CONFIG.get(key, "")
    try:
        v = emsdb.query_value(
            conn, "SELECT value FROM ops_config WHERE key = ?", (key,), None)
    except Exception:
        return str(default)
    return str(v) if v is not None else str(default)


def config_all(conn) -> dict:
    out = dict(DEFAULT_CONFIG)
    try:
        rows = emsdb.query(conn, "SELECT key, value FROM ops_config")
        for r in rows:
            out[r["key"]] = str(r["value"])
    except Exception:
        pass
    return out


def config_set(conn, body: dict, username: str) -> dict:
    """写通用配置。未知 key 明确拒绝；枚举值越界明确拒绝（不许静默吞掉）。"""
    unknown = [k for k in body if k not in CONFIG_KEYS]
    if unknown:
        raise ConfigError("未知配置项：" + ", ".join(sorted(unknown)))
    if not body:
        raise ConfigError("没有要保存的配置项")
    changed = {}
    for k, v in body.items():
        val = str(v if v is not None else "")
        allowed = CONFIG_KEYS[k][1]
        if allowed is not None and val not in allowed:
            raise ConfigError("%s 只能是 %s" % (k, " / ".join(allowed)))
        if allowed is None:
            try:
                f = float(val)
            except (TypeError, ValueError):
                raise ConfigError("%s 必须是数字" % k)
            if f < 0:
                raise ConfigError("%s 不能为负" % k)
        # 先查再写：不依赖 SQLite 的 ON CONFLICT DO UPDATE（现场 Python 3.8
        # 自带的 sqlite 版本不确定），且 note 列不会被 INSERT OR REPLACE 抹掉。
        exists = emsdb.query_value(
            conn, "SELECT 1 FROM ops_config WHERE key = ?", (k,), None)
        if exists:
            conn.execute("UPDATE ops_config SET value=?, updated_at=?, updated_by=?"
                         " WHERE key=?", (val, _now(), username, k))
        else:
            conn.execute(
                "INSERT INTO ops_config(key, value, note, updated_at, updated_by)"
                " VALUES(?,?,?,?,?)",
                (k, val, CONFIG_KEYS[k][2], _now(), username))
        changed[k] = val
    conn.commit()
    # 写回校验：读回值与提交值必须一致，否则视为静默失败
    for k, val in changed.items():
        got = emsdb.query_value(
            conn, "SELECT value FROM ops_config WHERE key = ?", (k,), None)
        if str(got) != val:
            raise ConfigError("配置 %s 写回不一致（提交 %r，读回 %r）" % (k, val, got))
    return {"ok": True, "changed": changed, "config": config_all(conn)}


def list_all(conn) -> dict:
    """页面一次性取全：12 项能力 + 六类配置 + 通用配置 + 绑定状态。"""
    items = {}
    for kind, spec in KINDS.items():
        try:
            rows = emsdb.query(conn, "SELECT * FROM %s ORDER BY %s" %
                               (spec["table"], spec["pk"]))
        except Exception:
            rows = []
        out = []
        for r in rows:
            d = dict(r)
            for fd in spec["fields"]:
                if fd["type"] == "json" and isinstance(d.get(fd["key"]), str):
                    try:
                        d[fd["key"]] = json.loads(d[fd["key"]] or "[]")
                    except (TypeError, ValueError):
                        d[fd["key"]] = []
            out.append(d)
        items[kind] = out
    return {
        "schema_version": emsdb.SCHEMA_VERSION,
        "capabilities": [
            {"id": c[0], "group": c[1], "title": c[2], "source": c[3],
             "kind": c[4], "runtime_bound": c[5], "binding_note": c[6]}
            for c in CAPABILITIES],
        "kinds": {k: {"label": v["label"], "pk": v["pk"],
                      "fields": v["fields"], "capability": v["capability"]}
                  for k, v in KINDS.items()},
        "config": config_all(conn),
        "config_keys": {k: {"default": v[0], "options": v[1], "note": v[2]}
                        for k, v in CONFIG_KEYS.items()},
        "items": items,
        "bindings": BINDINGS,
        "layer_note": "本页能力均在平台侧保存与生效。标注「实时层待桥接」的项目，配置已可存可改，"
                      "但尚未建立到实时控制回路的下发通道，因此不宣称已影响实时控制。",
    }


def _validate(kind: str, row: dict) -> dict:
    spec = KINDS[kind]
    pk = spec["pk"]
    rid = str(row.get(pk) or "").strip()
    if not rid:
        raise ConfigError("缺少必填主键 %s" % pk)
    if len(rid) > 64:
        raise ConfigError("%s 过长（上限 64）" % pk)
    data = {pk: rid}
    for fd in spec["fields"]:
        key, typ = fd["key"], fd["type"]
        if key == pk:
            continue
        if key not in row:
            if fd.get("required"):
                raise ConfigError("缺少必填字段 %s" % fd["label"])
            continue
        v = row[key]
        if typ == "bool":
            data[key] = 1 if v in (1, True, "1", "true", "on") else 0
        elif typ == "number":
            try:
                data[key] = float(v)
            except (TypeError, ValueError):
                raise ConfigError("%s 必须是数字" % fd["label"])
        elif typ == "json":
            if isinstance(v, str):
                try:
                    v = json.loads(v or "[]")
                except (TypeError, ValueError):
                    raise ConfigError("%s 不是合法 JSON" % fd["label"])
            if not isinstance(v, (list, dict)):
                raise ConfigError("%s 必须是数组或对象" % fd["label"])
            data[key] = json.dumps(v, ensure_ascii=False)
        elif typ == "select":
            sv = str(v)
            if fd.get("options") and sv not in fd["options"]:
                raise ConfigError("%s 只能是 %s" %
                                  (fd["label"], " / ".join(fd["options"])))
            data[key] = sv
        else:
            data[key] = str(v)[:500]
    # 必填字段兜底（即使没出现在 row 里）
    for fd in spec["fields"]:
        if fd.get("required") and fd["key"] != pk and fd["key"] not in data:
            raise ConfigError("缺少必填字段 %s" % fd["label"])
    return data


def policy_upsert(conn, kind: str, row: dict, username: str) -> dict:
    if kind not in KINDS:
        raise ConfigError("未知配置类型：" + str(kind))
    spec = KINDS[kind]
    data = _validate(kind, row)
    pk = spec["pk"]
    table = spec["table"]
    data["updated_at"] = _now()
    data["updated_by"] = username
    cols = list(data.keys())
    exists = emsdb.query_value(
        conn, "SELECT 1 FROM %s WHERE %s = ?" % (table, pk), (data[pk],), None)
    if exists:
        sets = ", ".join("%s = ?" % c for c in cols if c != pk)
        conn.execute("UPDATE %s SET %s WHERE %s = ?" % (table, sets, pk),
                     [data[c] for c in cols if c != pk] + [data[pk]])
    else:
        conn.execute("INSERT INTO %s (%s) VALUES (%s)" %
                     (table, ", ".join(cols), ", ".join("?" for _ in cols)),
                     [data[c] for c in cols])
    conn.commit()
    got = emsdb.query_one(conn, "SELECT * FROM %s WHERE %s = ?" %
                          (table, pk), (data[pk],))
    if not got:
        raise ConfigError("写入后读不到 %s=%s（静默失败）" % (pk, data[pk]))
    return {"ok": True, "kind": kind, "id": data[pk], "item": dict(got)}


def policy_delete(conn, kind: str, rid: str) -> dict:
    if kind not in KINDS:
        raise ConfigError("未知配置类型：" + str(kind))
    spec = KINDS[kind]
    rid = str(rid or "").strip()
    if not rid:
        raise ConfigError("缺少要删除的 %s" % spec["pk"])
    cur = conn.execute("DELETE FROM %s WHERE %s = ?" %
                       (spec["table"], spec["pk"]), (rid,))
    conn.commit()
    if not cur.rowcount:
        raise ConfigError("记录不存在：%s=%s" % (spec["pk"], rid))
    return {"ok": True, "kind": kind, "id": rid, "deleted": cur.rowcount}


# ---------------------------------------------------------------------
# 故障确认闭环（真实写 alarm 表）
# ---------------------------------------------------------------------
def ack_alarms(conn, body: dict, username: str) -> dict:
    raw = body.get("ids")
    if isinstance(raw, (int, float, str)):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ConfigError("ids 必须是非空数组（支持批量）")
    ids = []
    for x in raw:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            raise ConfigError("告警 id 必须是整数：%r" % x)
    note = str(body.get("note") or "").strip()
    if not note:
        raise ConfigError("关闭故障必须填写处理意见（不许空意见静默确认）")
    batch = str(body.get("batch") or _now())
    marks = ", ".join("?" for _ in ids)
    found = emsdb.query(conn, "SELECT alarm_id FROM alarm WHERE alarm_id IN (%s)" % marks, ids)
    found_ids = {int(r["alarm_id"]) for r in found}
    missing = [i for i in ids if i not in found_ids]
    if missing:
        raise ConfigError("告警不存在：" + ", ".join(str(i) for i in missing[:10]))
    conn.execute("UPDATE alarm SET ack_state='acked', ack_by=?, ack_at=?, ack_note=?,"
                 " ack_batch=? WHERE alarm_id IN (%s)" % marks,
                 [username, _now(), note[:500], batch] + ids)
    conn.commit()
    got = emsdb.query_value(
        conn, "SELECT COUNT(*) FROM alarm WHERE alarm_id IN (%s) AND ack_state='acked'" % marks,
        ids, 0)
    if got != len(ids):
        raise ConfigError("确认写回不一致（期望 %d，实得 %d）" % (len(ids), got))
    return {"ok": True, "acked": len(ids), "ids": ids, "batch": batch, "note": note[:500]}


def ack_list(conn) -> list[dict]:
    return emsdb.query(
        conn, "SELECT alarm_id, ts, level, alarm_type, ack_state, ack_by, ack_at,"
              " ack_note, ack_batch FROM alarm WHERE ack_state='acked'"
              " ORDER BY ack_at DESC LIMIT 50")


# ---------------------------------------------------------------------
# 只读回看：需量 / 秒级 / 策略回溯 / 收益偏差
# ---------------------------------------------------------------------
def review(conn, query: dict) -> dict:
    out = {"note": "四项回看均为只读，从平台库现有数据实算；缺数据显式标注，不 0 填充。"}

    # ⑤ 需量回看 —— 按日最大需量 + 按小时聚合的热力网格
    daily = emsdb.query(
        conn, "SELECT date, scenario_id, peak_grid_kw FROM energy_statistics"
              " ORDER BY date, scenario_id")
    max_demand = None
    for r in daily:
        v = r.get("peak_grid_kw")
        if v is not None and (max_demand is None or float(v) > max_demand):
            max_demand = float(v)
    sc = str((query.get("scenario") or ["normal"])[0]
             if isinstance(query.get("scenario"), list) else query.get("scenario") or "normal")
    hour_rows = emsdb.query(
        conn, "SELECT CAST(t_s/3600 AS INTEGER) AS hh, MAX(ABS(p_grid_kw)) AS peak"
              " FROM step_record WHERE scenario_id=? GROUP BY hh ORDER BY hh", (sc,))
    out["demand"] = {
        "scenario": sc,
        "max_demand_kw": max_demand,
        "daily": [dict(r) for r in daily[:60]],
        "heatmap": [{"hour": int(r["hh"]), "peak_grid_kw": r["peak"]} for r in hour_rows],
        "data_note": "库内为仿真日数据；热力图按 t_s/3600 聚合 p_grid_kw 绝对值最大值，"
                     "不是真实现场月度需量报表。" if hour_rows else "无时序数据，热力图为空（未接入）",
    }

    # ⑥ 秒级曲线 —— 实际粒度由相邻 t_s 差算出，绝不按目标粒度伪造
    pts = emsdb.query(
        conn, "SELECT t_s, p_grid_kw, soc, p_cmd_kw FROM step_record"
              " WHERE scenario_id=? ORDER BY t_s DESC LIMIT 120", (sc,))
    pts = [dict(r) for r in pts][::-1]
    gran = None
    if len(pts) >= 2:
        diffs = [float(pts[i + 1]["t_s"]) - float(pts[i]["t_s"])
                 for i in range(len(pts) - 1)]
        diffs = [d for d in diffs if d > 0]
        if diffs:
            gran = round(sum(diffs) / len(diffs), 3)
    out["seconds"] = {
        "scenario": sc,
        "actual_granularity_s": gran,
        "target_granularity_s": float(config_get(conn, "target_sample_granularity_s", "1")),
        "points": pts,
        "data_note": ("实际粒度 %s s；0.1 s 实时循环与平台库之间是 10 s 落库粒度，"
                      "秒级原始采集尚未接入，本曲线不插值、不伪造。" % gran) if gran
                     else "无时序数据或未算出粒度，曲线为空（未接入）",
    }

    # ⑪ 策略变更回溯 —— 从 audit_log 按动作筛选
    acts = ("strategy_update", "mode_activate", "command_send", "command_shadow",
            "ops_config_set", "ops_policy_upsert", "ops_policy_delete", "ops_alarm_ack")
    marks = ", ".join("?" for _ in acts)
    arows = emsdb.query(
        conn, "SELECT id, ts, username, action, target, detail FROM audit_log"
              " WHERE action IN (%s) ORDER BY id DESC LIMIT 200" % marks, acts)
    out["audit"] = {
        "total": len(arows), "actions": list(acts), "items": [dict(r) for r in arows],
        "data_note": "按策略相关动作筛选的完整审计流水（哈希链仍在，本视图不改库）。",
    }

    # ⑨ 收益偏差 —— actual / 无储能基线 / 预期目标 / 偏差
    econ = emsdb.query_one(
        conn, "SELECT scenario_id, net_benefit_cny, saving_total_cny,"
              " cost_total_cny, cost_total_base_cny FROM economics WHERE scenario_id=?", (sc,)) or {}
    tgt = emsdb.query_one(
        conn, "SELECT * FROM econ_target WHERE scenario_id=?", (sc,)) or {}
    actual = econ.get("net_benefit_cny")
    baseline = econ.get("cost_total_base_cny")
    target = tgt.get("expected_benefit_cny")
    dev = None
    if actual is not None and target is not None:
        dev = round(float(actual) - float(target), 3)
    out["econ"] = {
        "scenario": sc,
        "actual_benefit_cny": actual,
        "no_storage_baseline_cny": baseline,
        "expected_target_cny": target,
        "deviation_cny": dev,
        "deviation_pct": (round(dev / float(target) * 100, 2)
                          if dev is not None and float(target) else None),
        "target_set": bool(tgt),
        "data_note": "economics 表已有「无储能基线」；本项补充可配的预期目标与偏差。"
                     if tgt else "尚未设置预期目标，偏差显示为 —，不是 0。",
    }
    return out


# ---------------------------------------------------------------------
# 电价模板 → 编译期常量头（server.py 的 __raw__ 通道直接下载）
# ---------------------------------------------------------------------
TOU_KEYS = ("valley", "flat", "peak", "sharp")


def tou_header(conn, tpl_id: str = "") -> dict:
    row = None
    if tpl_id:
        row = emsdb.query_one(conn, "SELECT * FROM tou_tariff WHERE tpl_id=?", (tpl_id,))
    if not row:
        row = emsdb.query_one(conn, "SELECT * FROM tou_tariff WHERE enabled=1"
                                    " ORDER BY tpl_id LIMIT 1")
    if not row:
        raise ConfigError("没有可用的分时电价模板，请先在页面上保存一份")
    try:
        segs = json.loads(row["segments"] or "[]")
    except (TypeError, ValueError):
        raise ConfigError("模板 segments 不是合法 JSON")
    if not isinstance(segs, list) or not segs:
        raise ConfigError("模板时段为空，无法导出")
    prices = {}
    for s in segs:
        if not isinstance(s, dict):
            continue
        k = str(s.get("key") or "").strip().lower()
        if k in TOU_KEYS:
            try:
                prices[k] = float(s.get("price_cny_kwh"))
            except (TypeError, ValueError):
                raise ConfigError("时段 %s 的电价必须是数字" % k)
    # 不 0 填充：缺哪一段就明确报错，避免导出一份看似完整实则缺段的头文件
    missing = [k for k in TOU_KEYS if k not in prices]
    if missing:
        raise ConfigError("模板缺少时段：" + ", ".join(missing) +
                          "（需 valley/flat/peak/sharp 四段齐全，不许 0 填充冒充）")
    lines = [
        "/* 由 EMS 平台「分时电价模板」导出：%s */" % str(row["tpl_id"]),
        "/* 编译期常量，运行时不读文件、不查库 —— 不破坏 07/ 的 0.1 s 实时性。",
        "   修改本文件后需重新编译 07/ 才生效；平台侧模板是本文件的唯一来源。 */",
        "#ifndef EMS_TOU_CONFIG_H",
        "#define EMS_TOU_CONFIG_H",
        "",
    ]
    for k in TOU_KEYS:
        lines.append("#define EMS_TOU_%s_CNY_KWH  %.6f" % (k.upper(), prices[k]))
    lines += [
        "",
        "/* 四段互斥时的单价选择；全 0 视为谷段（与 07/ 原 valley?0.30:0.90 同构） */",
        "static inline double ems_tou_price_of(int valley, int flat, int peak, int sharp)",
        "{",
        "    if (sharp) return EMS_TOU_SHARP_CNY_KWH;",
        "    if (peak)  return EMS_TOU_PEAK_CNY_KWH;",
        "    if (flat)  return EMS_TOU_FLAT_CNY_KWH;",
        "    if (valley) return EMS_TOU_VALLEY_CNY_KWH;",
        "    return EMS_TOU_VALLEY_CNY_KWH;",
        "}",
        "",
        "/* 07/ 现有实时循环只区分「谷 / 非谷」两档：保持原判定语义，",
        "   数值改由本文件提供（改电价不再动算法源码）。 */",
        "static inline double ems_tou_price_two_tier(int valley)",
        "{",
        "    return valley ? EMS_TOU_VALLEY_CNY_KWH : EMS_TOU_PEAK_CNY_KWH;",
        "}",
        "",
        "#endif /* EMS_TOU_CONFIG_H */",
        "",
    ]
    return {"__raw__": True, "body": "\n".join(lines),
            "filename": "tou_config.h", "content_type": "text/plain; charset=utf-8",
            "tpl_id": str(row["tpl_id"]), "prices": prices}


def ota_precheck_json(conn) -> dict:
    """生成 22/ 升级器读的规则文件（现场拷到 <root>/ota/precheck.json 才启用）。"""
    return {
        "min_soc_pct": float(config_get(conn, "ota_min_soc_pct", "20")),
        "require_idle": bool(int(config_get(conn, "ota_require_idle", "1") or 0)),
        "note": "由 14/ 平台导出；22/ota.py prepare 前严格检查，"
                "缺 shared/run_state.json 或缺少 soc_pct 时明确拒绝升级。",
    }
