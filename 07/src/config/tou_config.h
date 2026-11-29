/* =====================================================================
   07/ 分时电价编译期常量 —— M1「把写死的 0.30/0.90 变成可配模板」

   ★ 唯一来源：14/ 平台「策略与运维配置」页的分时电价模板，
     通过 GET /api/ops/export/tou-header 导出覆盖本文件。
     修改后**必须重新编译 07/** 才生效 —— 这是刻意的编译期约束：
     实时循环不读文件、不查 SQLite，避免把 IO 引入 0.1 s 控制路径。

   ★ 运行时行为不变：下面全是宏与 static inline，默认数值与改造前的
     valley ? 0.30 : 0.90 逐位相同。ems_tou_price_two_tier() 保留
     07/ 现有的「谷 / 非谷」两档判定语义，只是把数值换成这里的宏。
   ===================================================================== */
#ifndef EMS_TOU_CONFIG_H
#define EMS_TOU_CONFIG_H

#define EMS_TOU_VALLEY_CNY_KWH  0.300000
#define EMS_TOU_FLAT_CNY_KWH    0.600000
#define EMS_TOU_PEAK_CNY_KWH    0.900000
#define EMS_TOU_SHARP_CNY_KWH   1.200000

/* 四段互斥时的单价选择；优先级 尖 > 峰 > 平 > 谷。 */
static inline double ems_tou_price_of(int valley, int flat, int peak, int sharp)
{
    if (sharp) return EMS_TOU_SHARP_CNY_KWH;
    if (peak)  return EMS_TOU_PEAK_CNY_KWH;
    if (flat)  return EMS_TOU_FLAT_CNY_KWH;
    if (valley) return EMS_TOU_VALLEY_CNY_KWH;
    return EMS_TOU_VALLEY_CNY_KWH;
}

/* 07/ 现有实时循环只区分「谷 / 非谷」两档：保持原判定语义，
   数值改由本文件提供（改电价不再动算法源码）。 */
static inline double ems_tou_price_two_tier(int valley)
{
    return valley ? EMS_TOU_VALLEY_CNY_KWH : EMS_TOU_PEAK_CNY_KWH;
}

#endif /* EMS_TOU_CONFIG_H */
