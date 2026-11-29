// =====================================================================
// EMS 点表定义（实现）—— 与 07/src/memory_device_io.h 的 mem_point:: 一一对应
//
// 默认值取自 DeviceLimits / PlantConfig 的默认，保证 RtDbDeviceIO 与
// MemoryDeviceIO 在"未做任何注入"时行为一致。
// =====================================================================

#include "ems_point_table.h"

#include <math.h>   // NAN —— UDEF 槽位的"未配置"哨兵值

// 编译期守卫（C99 没有 static_assert，用"负长度数组"等价表达）：
//   EMS_UDEF_END 必须等于 EMS_POINT_COUNT。
// 为什么要它：这两个数一处是"点区边界"、一处是"数组长度"，
//   加点时只改一处 → 数组少一个元素（C 会把缺的元素补 0，**不报错**）→
//   某个点名字变成 NULL，现场表现为"点名对得上、值全是隔壁点的"。
// v1.13 起哨兵从 EMS_EXT_END 移到 EMS_UDEF_END（EXT 之后还有 UDEF 区），
// 两条都必须成立：EXT 区仍在 32..39、UDEF 区紧接其后。
typedef char ems_udef_end_must_equal_point_count
    [(EMS_UDEF_END == EMS_POINT_COUNT) ? 1 : -1];
typedef char ems_udef_begin_must_follow_ext
    [(EMS_UDEF_BEGIN == EMS_EXT_END) ? 1 : -1];
typedef char ems_ext_must_have_8_slots
    [(EMS_EXT_END - EMS_EXT_BEGIN == 8) ? 1 : -1];
typedef char ems_udef_must_have_32_slots
    [(EMS_UDEF_END - EMS_UDEF_BEGIN == 32) ? 1 : -1];

const char* const EMS_POINT_NAMES[EMS_POINT_COUNT] = {
    "MEAS.P_LOAD", "MEAS.P_PV", "MEAS.P_BAT", "MEAS.P_GRID",
    "MEAS.SOC", "MEAS.T_C", "MEAS.SOH",
    "CMD.P_BAT", "CMD.P_UPPER", "CMD.P_LOWER",
    "CFG.BAT_CAP_KWH", "CFG.PCS_MAX_CHG", "CFG.PCS_MAX_DIS",
    "CFG.BMS_CHG_LIM", "CFG.BMS_DIS_LIM", "CFG.TRANSFORMER_KVA",
    "CFG.D_TARGET", "CFG.TAU_S", "CFG.PCS_RAMP_KW_PER_S", "CFG.PCS_STANDBY",
    "CFG.ETA_CHG", "CFG.ETA_DIS", "CFG.SOC_PHYS_MIN", "CFG.SOC_PHYS_MAX",
    "STA.BMS_COMM_OK", "STA.PCS_COMM_OK", "STA.METER_COMM_OK",
    "STA.PCS_FAULT", "STA.OFFLINE", "STA.DATA_VALID",
    "STA.BMS_CHG_FORBID", "STA.BMS_DIS_FORBID",
    // ---- EXT：外部设定（调度 → EMS）----
    "EXT.P_SETPOINT", "EXT.P_UPPER_SET", "EXT.P_LOWER_SET", "EXT.D_TARGET",
    "EXT.PCS_ONOFF", "EXT.EMS_ENABLE", "EXT.SEQ", "EXT.TS",
    // ---- UDEF：开放扩展区（v1.13）----
    // 名字刻意是**通用槽位号**，不是物理量名：物理量由 config/point-map/udef.csv
    // 声明（"第 7 槽 = 直流侧绝缘电阻 / MΩ / IOA 4020"）。这样现场加点只改配置，
    // 不动代码、不重编译 —— 这是"开放词表"的全部意义。
    "UDEF.01", "UDEF.02", "UDEF.03", "UDEF.04", "UDEF.05", "UDEF.06",
    "UDEF.07", "UDEF.08", "UDEF.09", "UDEF.10", "UDEF.11", "UDEF.12",
    "UDEF.13", "UDEF.14", "UDEF.15", "UDEF.16", "UDEF.17", "UDEF.18",
    "UDEF.19", "UDEF.20", "UDEF.21", "UDEF.22", "UDEF.23", "UDEF.24",
    "UDEF.25", "UDEF.26", "UDEF.27", "UDEF.28", "UDEF.29", "UDEF.30",
    "UDEF.31", "UDEF.32"
};

const char* const EMS_POINT_UNITS[EMS_POINT_COUNT] = {
    "kW", "kW", "kW", "kW", "%", "degC", "%",
    "kW", "kW", "kW",
    "kWh", "kW", "kW", "kW", "kW", "kVA",
    "kW", "s", "kW/s", "kW", "-", "-", "-", "-",
    "bool", "bool", "bool", "bool", "bool", "bool",
    "bool", "bool",
    "kW", "kW", "kW", "kW", "bool", "bool", "-", "s",
    // UDEF 的单位由 udef.csv 声明，点表里**留空**。
    // 为什么不在这里写 "-" 或 "": 单位是"这个量是什么"的一部分，槽位在没被
    // 声明之前没有单位可言。留空串让 self_check 的逐字比对保持确定性
    // （共享内存里就是这个空串），而 udef.csv 里的单位只作人眼展示与 104 上送。
    "", "", "", "", "", "", "", "",
    "", "", "", "", "", "", "", "",
    "", "", "", "", "", "", "", "",
    "", "", "", "", "", "", "", ""
};

const double EMS_POINT_DEFAULTS[EMS_POINT_COUNT] = {
    // 量测：默认 0（SOC / SOH 例外，由设备侧刷新）
    0.0, 0.0, 0.0, 0.0,
    0.50, 25.0, 1.0,
    // 指令
    0.0, 0.0, 0.0,
    // 配置（与 PlantConfig 默认对齐：容量 1000kWh、PCS 200kW、站用电 2kW）
    1000.0, 200.0, 200.0, 200.0, 200.0, 250.0,
    250.0, 0.0, 1e9, 2.0,
    1.0, 1.0, 0.05, 0.95,
    // 状态（全正常）
    1.0, 1.0, 1.0, 0.0, 0.0, 1.0,
    // BMS 禁充放：默认 **0 = 允许**。
    // 刻意不设成 1：默认禁充放会让"设备侧尚未上线"直接锁死 [0,0]（冷启动
    // 不可用），而"允许"与修复前的行为逐位一致，不引入新风险。安全性由
    // 05/ 的 bms_comm_lost → [0,0] 独立承担（那条路径不依赖本点）。
    0.0, 0.0,
    // ---- EXT：外部设定（A3.1）----
    // ★ 取法与 A1 同一条纪律：**默认值必须落在"不引入新约束 / 不改变现状"的那一侧**。
    //   默认落在"施加约束"那一侧 = 冷启动就带上一个没人下过的约束。
    0.0,     // EXT.P_SETPOINT   0 kW 对储能不是有意义的指令（停机另有 5001 遥控）
             //                  → 天然作"无设定"哨兵，不施加任何约束
    1e9,     // EXT.P_UPPER_SET  与 CFG.PCS_RAMP_KW_PER_S 同款"极大数 = 不限制"约定
    -1e9,    // EXT.P_LOWER_SET  同上，反向
    0.0,     // EXT.D_TARGET     0 = 不覆盖 CFG.D_TARGET
    1.0,     // EXT.PCS_ONOFF    默认在线
    1.0,     // EXT.EMS_ENABLE   ★ 默认 **1 = 允许 EMS 接管**。
             //   若默认 0，则"调度还没发过任何命令"就等于"调度闭锁了 EMS"
             //   → 一上线 EMS 只监视不调节，冷启动不可用。
             //   这与 A1 把禁充放位默认成 0 是同一类坑，处置也相同。
    0.0,     // EXT.SEQ          0 = 从未收到过任何外部设定 → 整区视为无效
    0.0,     // EXT.TS           0 = 从未
    // ---- UDEF：开放扩展区（v1.13）----
    // ★ 默认值是 **NaN**，不是 0。这条不是风格问题，是安全口径：
    //     · 绝缘电阻 0 MΩ = 绝缘击穿（最严重的故障之一）
    //     · 簇电压极差 0 V = 一致性完美（最健康的状态）
    //   同一个 0 在不同量纲下含义完全相反。而"槽位没人声明"这件事**必须
    //   能被下游认出来** —— double 里只有 NaN 是无歧义的"未知/未配置"。
    //   所以未在 udef.csv 里声明的槽位，全段保持 NaN；下游见到 NaN 就知道
    //   "这不是数据"，而不是"读到 0"。
    //   ★ 与站级汇聚那条判据是同一个哲学：`ems_rt_db_setup()` 建段时会给
    //     每个点写"默认值 + 品质 GOOD + 时标现在"，所以"没配"和"值是 0"
    //     在 值/品质/时标 三维上不可区分 —— 只有哨兵值 / sequence 能做到。
    NAN, NAN, NAN, NAN, NAN, NAN, NAN, NAN,
    NAN, NAN, NAN, NAN, NAN, NAN, NAN, NAN,
    NAN, NAN, NAN, NAN, NAN, NAN, NAN, NAN,
    NAN, NAN, NAN, NAN, NAN, NAN, NAN, NAN
};

// ---------------------------------------------------------------------
// 点区归属
// ---------------------------------------------------------------------
const char* ems_zone_name(ems_point_zone_t z) {
    switch (z) {
        case EMS_ZONE_MEAS: return "MEAS";
        case EMS_ZONE_CMD:  return "CMD";
        case EMS_ZONE_CFG:  return "CFG";
        case EMS_ZONE_STA:  return "STA";
        case EMS_ZONE_EXT:  return "EXT";
        case EMS_ZONE_UDEF: return "UDEF";
        default:            return "INVALID";
    }
}

ems_point_zone_t ems_point_zone_of(int index) {
    // ★ 全部用**枚举值**写边界，不抄数字 —— 点表一动，这里跟着动。
    // ★ v1.13 起最后一档不能再写 `return EMS_ZONE_EXT`：EXT 之后还有 UDEF 区，
    //   把它一起归成 EXT 会让"设备点表能不能绑这个点"的判据全错。
    if (index < 0 || index >= EMS_POINT_COUNT) return EMS_ZONE_INVALID;
    if (index < EMS_CMD_P_BAT)                 return EMS_ZONE_MEAS;
    if (index < EMS_CFG_CAP_KWH)               return EMS_ZONE_CMD;
    if (index < EMS_STA_BMS)                   return EMS_ZONE_CFG;
    if (index < EMS_EXT_BEGIN)                 return EMS_ZONE_STA;
    if (index < EMS_UDEF_BEGIN)                return EMS_ZONE_EXT;
    return EMS_ZONE_UDEF;
}
