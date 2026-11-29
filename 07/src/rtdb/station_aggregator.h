// =====================================================================
// 07/rtdb — 站级汇聚器（StationAggregator）
//
// 解决什么问题
// ------------
// v1.12 把点表改成「一台设备一张表」之后，**没有任何一台设备能给出 MEAS.P_LOAD**：
//
//     DEV-PCS-01  19 行   有 P_BAT / SOC / 三条指令 —— 没有 P_LOAD
//     DEV-PV-01    1 行   只有 P_PV
//     DEV-METER-01 2 行   只有 P_GRID / METER_COMM_OK
//
// 于是按台采集（--by-device）跑起来，MEAS.P_LOAD 永远是初值 0，
// 而 EMS 的 read_snapshot() 拿它当负荷 —— 闭环直接瘫掉（p_load ≈ 站用电）。
// 这不是"配错了"，是点表契约变了之后**缺一个写入者**。
//
// 为什么现实里也是算出来的，不是量出来的
// --------------------------------------
// 现场没有"负荷表"这只表：P_LOAD 是**变压器低压侧所有馈线的和**，没人装
// 一只总表去量它（装了也只是另一路计量，读数还要跟关口对账）。行业通行做法
// 就是用功率平衡反算：
//
//     P_LOAD = P_GRID + P_PV + P_BAT
//
// 三项各有来源（关口电表 / 逆变器 / PCS），P_LOAD 由此得出。
// 这与本仓库 13/ 仿真从站的口径**逐位一致**（bridge/plant_model.py：
// `p_grid = p_load - p_pv - p_bat`），所以「整站 32 点表」与「按台采集 + 汇聚」
// 两条路的 P_LOAD 可以拿来做逐位对账 —— 见 tests/test_station_aggregator.cpp。
//
// ★ 站用电（CFG.PCS_STANDBY）这里**不扣**。
//   07 的 RtDbDeviceIO::read_snapshot() 会把 MEAS.P_LOAD 加一次 CFG_STANDBY
//   当成"负荷侧"（与 PlantModel 同口径）。于是 MEAS.P_LOAD 这个点本身是
//   **不含站用电**的负荷，理论上汇聚应当减掉它。但 13/ 从站在整站表路径上
//   写进去的 P_LOAD 也没减（它把 p_load 直接给 P_LOAD，而 p_grid 里也没有
//   standby 项）—— 减了这一项，两条路就会差整整 5 kW，而"按台+汇聚"本该
//   **逐位复现**整站表。这里选"两条路一致"，并在两条路上都保持既有口径。
//   要改就两条路一起改（13/bridge 与 07 一起改），单改一边必差 5 kW。
//
// 谁能当这个写入者（唯一写入者纪律）
// ----------------------------------
// RT_DB 的纪律是「一个值只该有一个写入者」。本类只服务一种部署：
// **所有设备表的进程都不绑定 MEAS.P_LOAD**，由其中一台进程带
// `--aggregate-station` 兼职（main_field.cpp 会先查 is_mapped(EMS_P_LOAD)，
// 绑定过就拒绝启动，不做"两个人写同一个点、谁后写谁赢"）。
//
// 降级（本文件最要紧的一条）
// --------------------------
// 三项里任何一项**品质不是 GOOD**、**从没被真正写过**（初始化器默认值）或
// **超过 stale_s 没更新**，就：
//   · 已算过至少一次 → 把**上一次算出的值**以 UNCERTAIN 写回（值不动、品质降）；
//   · 一次都没算过   → **不写**（保留初值 0 + 初值品质，不冒充真实值）。
//
// 为什么不是"把 NG 的那一路当 0 继续算"：那会把一次通信中断变成一条
// "负荷突然掉了 150 kW"的假曲线，而 EMS 照常动作。宁可让 P_LOAD 停滞并被
// 标成不可信 —— 下游 RtDbDeviceIO::data_valid() 会因此判整拍无效，
// 05/ 的 fail-safe 把指令收到 [0,0]，这是可解释的停机，不是误动作。
// =====================================================================

#pragma once

#include "ems_point_table.h"   // 点表唯一真相源
#include "rtdb_device_io.h"    // RtDbPointWriter / rtdb_quality

#include <cmath>
#include <cstdio>
#include <ctime>
#include <string>

namespace ems {

class StationAggregator {
public:
    struct Config {
        // 输入点超过这么久没更新就降级。
        //   取 5 s：现场采集周期 100 ms ~ 1 s，5 s 已是 5~50 个周期；
        //   再短会把正常抖动当成故障，再长则一次掉线要等太久才暴露。
        double stale_s = 5.0;
        // 站里没有光伏测点（纯 IDC 场景）时置 false：P_LOAD = P_GRID + P_BAT。
        //   ★ 默认 true。默认 false 会让"光伏表还没接"和"站里没光伏"表现一致。
        bool   has_pv  = true;
    };

    struct Stats {
        long steps     = 0;  // 走了多少拍
        long published = 0;  // 写入 GOOD 的次数
        long degraded  = 0;  // 因输入不可信而**降级**的次数（含写 UNCERTAIN）
        long skipped   = 0;  // 降级且从未算出过 → 一个字都不写
    };

    StationAggregator() = default;

    // 借用装配层已经打开的那条 RT_DB 连接（一进程一条连接，别自己再 rt_db_init）
    void attach(rt_db_handle_t* h) { w_.attach(h); }
    bool is_open() const { return w_.ok(); }

    void set_config(const Config& c) { cfg_ = c; }
    const Config& config() const { return cfg_; }
    const Stats& stats() const { return st_; }
    double last_value() const { return last_; }
    const std::string& last_reason() const { return why_; }

    // =================================================================
    // 走一拍。now_unix_s = Unix 墙钟秒（调用方每个循环取一次即可）。
    // 返回 true = 本拍写入了 GOOD 的 P_LOAD。
    // =================================================================
    bool step(double now_unix_s) {
        ++st_.steps;
        if (!is_open()) { degrade("实时库连接不可用"); return false; }

        double g = 0.0, pv = 0.0, b = 0.0;
        long   qg = 0, qp = 0, qb = 0;
        double tg = 0.0, tp = 0.0, tb = 0.0;
        std::size_t wg = 0, wp = 0, wb = 0;

        if (!read(EMS_P_GRID, &g, &qg, &tg, &wg))            { degrade("MEAS.P_GRID 读不到"); return false; }
        if (cfg_.has_pv && !read(EMS_P_PV, &pv, &qp, &tp, &wp)) { degrade("MEAS.P_PV 读不到");  return false; }
        if (!read(EMS_P_BAT, &b, &qb, &tb, &wb))             { degrade("MEAS.P_BAT 读不到");  return false; }

        // ---- 品质 ----
        //   只看 GOOD 不够：一个进程死后，它最后写入的值**品质仍是 GOOD**，
        //   只有时标会停住。所以必须同时看新鲜度（下一段）。
        if (qg != rtdb_quality::kGood)                  { degrade("MEAS.P_GRID 品质非 GOOD"); return false; }
        if (cfg_.has_pv && qp != rtdb_quality::kGood)   { degrade("MEAS.P_PV 品质非 GOOD");   return false; }
        if (qb != rtdb_quality::kGood)                  { degrade("MEAS.P_BAT 品质非 GOOD");  return false; }

        // ---- 有没有被真正写过 ----
        //   ★ 初始化器建段时把每个点都写成默认值 0，**品质给 GOOD、时标给"现在"**。
        //     于是「设备还没接上」和「设备读到 0」在值/品质/时标上完全一样。
        //     序列号是唯一痕迹：初始化器直接写内存（sequence 恒 0），
        //     只有 rt_db_set_value() 会加 2。
        //     少了这一条，设备进程一台都没起来时，本汇聚器会发表一个
        //     "负荷 0 kW、品质 GOOD" 的结论 —— 正是本仓库反复防的假数据。
        if (wg == 0)                                    { degrade("MEAS.P_GRID 从未被写入（初始化器默认值）"); return false; }
        if (cfg_.has_pv && wp == 0)                     { degrade("MEAS.P_PV 从未被写入（初始化器默认值）");   return false; }
        if (wb == 0)                                    { degrade("MEAS.P_BAT 从未被写入（初始化器默认值）");  return false; }

        // ---- 新鲜度 ----
        //   ts <= 0 = 这个点从来没被写过（ems_rt_db_setup 建段时时标是 0）。
        //   这跟"写过 0"必须区分：前者是"没有数据"，后者是"数据是 0"。
        if (!fresh(tg, now_unix_s))                     { degrade("MEAS.P_GRID " + age_text(tg, now_unix_s)); return false; }
        if (cfg_.has_pv && !fresh(tp, now_unix_s))      { degrade("MEAS.P_PV "   + age_text(tp, now_unix_s)); return false; }
        if (!fresh(tb, now_unix_s))                     { degrade("MEAS.P_BAT "  + age_text(tb, now_unix_s)); return false; }

        // ---- 功率平衡 ----
        //   三项都可信才相加。任何一项缺失时**不做部分求和**（见文件头）。
        const double load = g + (cfg_.has_pv ? pv : 0.0) + b;
        if (!std::isfinite(load)) { degrade("三项求和不是有限值（NaN/Inf）"); return false; }

        if (!w_.write(EMS_P_LOAD, load, rtdb_quality::kGood)) {
            degrade("写 MEAS.P_LOAD 失败");
            return false;
        }
        last_      = load;
        have_last_ = true;
        ++st_.published;
        why_   = "正常";
        return true;
    }

    // 启动时打一行，说明本进程在这个站里承担什么角色
    std::string describe() const {
        char buf[256];
        std::snprintf(buf, sizeof(buf),
                      "P_LOAD = P_GRID%s + P_BAT（输入超过 %.1f s 未更新即降级）",
                      cfg_.has_pv ? " + P_PV" : "", cfg_.stale_s);
        return buf;
    }

private:
    // -----------------------------------------------------------------
    // 降级：已算过 → 用 UNCERTAIN 把上一次的值钉住；没算过 → 一个字都不写
    // -----------------------------------------------------------------
    void degrade(const std::string& reason) {
        why_ = reason;
        ++st_.degraded;
        if (have_last_) {
            w_.write(EMS_P_LOAD, last_, rtdb_quality::kUncertain);
        } else {
            ++st_.skipped;
        }
        // 第 1 次必喊，之后每 600 次（10 Hz ≈ 1 分钟）一次 —— 别每拍刷屏。
        // ★ 判据用累计 degraded，不用"自上次打印以来的计数"：那种写法在
        //   持续降级时会变成每拍都打（+1 就到 1 → 打印 → 归零 → 又是 1）。
        if (st_.degraded == 1 || st_.degraded % 600 == 0) {
            std::printf("  [WARN] 站级汇聚降级：%s —— %s\n", reason.c_str(),
                        have_last_ ? "P_LOAD 保持上次值并标为不可信"
                                   : "尚未算出过，本次不写（保留初值）");
        }
    }

    bool read(std::size_t idx, double* v, long* q, double* ts,
              std::size_t* writes) const {
        struct timespec t {};
        if (!w_.read(idx, v, q, &t)) return false;
        *ts     = static_cast<double>(t.tv_sec) + static_cast<double>(t.tv_nsec) * 1e-9;
        *writes = rt_db_get_point_writes(w_.handle(), idx);
        return true;
    }

    bool fresh(double ts, double now) const {
        if (ts <= 0.0)  return false;   // 从来没写过
        if (now <= 0.0) return true;    // 调用方没给墙钟 → 不判新鲜度
        if (ts > now)   return true;    // 时钟回拨/跨机偏差：不因此判死
        return (now - ts) <= cfg_.stale_s;
    }

    std::string age_text(double ts, double now) const {
        char buf[96];
        if (ts <= 0.0) {
            std::snprintf(buf, sizeof(buf), "从未被写入（时标 0）");
        } else {
            std::snprintf(buf, sizeof(buf), "已 %.1f s 未更新（上限 %.1f s）",
                          now - ts, cfg_.stale_s);
        }
        return buf;
    }

    RtDbPointWriter w_;
    Config           cfg_{};
    Stats            st_;
    bool             have_last_ = false;
    double           last_      = 0.0;
    std::string      why_       = "尚未运行";
};

}  // namespace ems
