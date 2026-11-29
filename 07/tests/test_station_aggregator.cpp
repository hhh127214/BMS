// =====================================================================
// 07/ 单元测试 —— 站级汇聚器（StationAggregator）
//
// 背景：v1.12 把点表改成「一台设备一张表」之后，PCS / PV / 电表三张设备表里
// 都没有 MEAS.P_LOAD。按台采集时它永远是初值 0，而 EMS 拿它当负荷 ——
// 闭环直接瘫掉。本组测的就是补上去的那一个写入者。
//
//   T41: 功率平衡 —— P_LOAD == P_GRID + P_PV + P_BAT（逐位，不是近似）
//   T42: 品质降级 —— 任一路品质非 GOOD：值保持上次、品质降 UNCERTAIN
//   T43: 从未算出过时的降级 —— **一个字都不写**，不冒充真实 0 值
//   T44: 陈旧降级 —— 品质仍是 GOOD 但时标停住，必须判降级
//        （这是本组的分水岭：只看品质位的实现会在这里全绿，而现场是坏的）
//   T45: 恢复 —— 三路重新新鲜后回到 GOOD，值跟着新值走
//   T46: 无光伏站 —— has_pv=false 时 P_LOAD = P_GRID + P_BAT
//   T47: 下游口径 —— RtDbDeviceIO::read_snapshot 读到 p_load = P_LOAD + 站用电
//   T48: 统计计数自洽（published + degraded == steps）
//
// ★ 本文件**故意不中途 reset 段**：Windows 上 ems_rt_db_setup(reset=true) 重建段
//   之后，已经打开的旧句柄仍然映射着旧内容（段被刻意保活，见 ems_rt_db_setup.c）。
//   所以 T43（"从来没写过"）必须放在最前面、用刚建好的空段来测。
//
// 编译（见 07/scripts/build_test_rtdb.bat）：
//   需要链接 rt_db_api.o / ems_point_table.o / ems_rt_db_setup.o
// =====================================================================

#include "data_models.h"
#include "ems_point_table.h"
#include "ems_rt_db_setup.h"
#include "rt_db_api.h"
#include "rtdb_device_io.h"
#include "station_aggregator.h"

#include <chrono>
#include <cmath>
#include <cstdio>
#include <iostream>
#include <string>

using namespace ems;

static int g_pass = 0;
static int g_fail = 0;

#define EXPECT(cond)                                                      \
    do {                                                                  \
        if (cond) {                                                       \
            ++g_pass;                                                     \
        } else {                                                          \
            ++g_fail;                                                     \
            std::cerr << "  FAIL  " << __FILE__ << ":" << __LINE__        \
                      << " : " << #cond << std::endl;                     \
        }                                                                 \
    } while (0)

// ---- 测试装置 ----
static rt_db_handle_t g_h{};
static RtDbPointWriter g_w;

static bool init_env() {
    bool created = false;
    if (!ems_rt_db_setup(/*reset=*/true, &created)) return false;
    if (!rt_db_init(&g_h, nullptr)) return false;
    g_w.attach(&g_h);
    return true;
}

static double get(std::size_t i) {
    double v = -12345.0;
    if (!rt_db_get_value(&g_h, i, &v, nullptr, nullptr)) return -12345.0;
    return v;
}

static long get_quality(std::size_t i) {
    long q = -1;
    if (!rt_db_get_value(&g_h, i, nullptr, &q, nullptr)) return -1;
    return q;
}

static void set_pt(std::size_t i, double v, long q = rtdb_quality::kGood) {
    g_w.write(i, v, q);
}

static double now_unix() {
    // 用 steady_clock 会得到"开机以来的秒数"，与写者打的墙钟时标对不上，
    // 新鲜度判定就永远是"未来"（负年龄）。必须是墙钟。
    return std::chrono::duration<double>(
               std::chrono::system_clock::now().time_since_epoch()).count();
}

// 三路一起写（GOOD），返回这次的和
static double put_three(double g, double pv, double b) {
    set_pt(EMS_P_GRID, g);
    set_pt(EMS_P_PV,   pv);
    set_pt(EMS_P_BAT,  b);
    return g + pv + b;
}

int main() {
    std::cout << "=========================================================\n"
              << " 07/ 站级汇聚器单元测试（T41 ~ T48）\n"
              << "    P_LOAD = P_GRID + P_PV + P_BAT\n"
              << "=========================================================\n";

    if (!init_env()) {
        std::cerr << "[FAIL] 建不出共享内存段，无法继续\n";
        return 1;
    }

    StationAggregator agg;
    agg.attach(&g_h);
    EXPECT(agg.is_open());
    if (!agg.is_open()) {
        std::cerr << "[FAIL] 汇聚器 attach 失败（句柄无效）\n";
        return 1;
    }

    StationAggregator::Config cfg;
    cfg.stale_s = 5.0;
    cfg.has_pv  = true;
    agg.set_config(cfg);

    // =================================================================
    // T43 从未算出过时的降级：一个字都不写
    //   ★ 必须第一个跑：段里三路还是"从没被写过"（时标 0、品质 BAD）
    // =================================================================
    {
        StationAggregator virgin;
        virgin.attach(&g_h);
        virgin.set_config(cfg);

        EXPECT(!virgin.step(now_unix()));
        EXPECT(virgin.stats().skipped == 1);
        EXPECT(virgin.stats().degraded == 1);
        EXPECT(virgin.stats().published == 0);
        // 关键：没算出过就不能写 0 —— 0 会被下游读成"负荷 0 kW"。
        //   判据用**写入计数**而不是品质位：初始化器建段时把每个点都写成
        //   默认值 0、品质 GOOD、时标"现在"，所以品质与值都分辨不出
        //   「设备没接上」和「设备读到 0」—— 只有序列号能（见 rt_db_api.h）。
        EXPECT(rt_db_get_point_writes(&g_h, EMS_P_LOAD) == 0);
        EXPECT(get(EMS_P_LOAD) == 0.0);
        // 原因必须说清是"从来没被写过"，而不是笼统的"品质差"
        EXPECT(virgin.last_reason().find("从未") != std::string::npos);
    }

    // =================================================================
    // T41 功率平衡（逐位）
    // =================================================================
    {
        const double g = 199.3, pv = 150.0, b = 32.7;
        const double sum = put_three(g, pv, b);
        const double t   = now_unix();
        EXPECT(agg.step(t));
        // 逐位相等，不是 |a-b|<eps：汇聚器做的就是这一条加法，
        // 一旦它多减了站用电、或者某一项取了绝对值，这里立刻红。
        EXPECT(get(EMS_P_LOAD) == sum);
        EXPECT(get_quality(EMS_P_LOAD) == rtdb_quality::kGood);
        EXPECT(agg.stats().published == 1);
    }

    // =================================================================
    // T42 品质降级：值保持上次、品质降 UNCERTAIN
    // =================================================================
    {
        const double before = get(EMS_P_LOAD);
        set_pt(EMS_P_PV, 150.0, rtdb_quality::kBad);
        EXPECT(!agg.step(now_unix()));
        EXPECT(get(EMS_P_LOAD) == before);                           // 值不动
        EXPECT(get_quality(EMS_P_LOAD) == rtdb_quality::kUncertain); // 品质降
        EXPECT(agg.stats().degraded == 1);
        EXPECT(agg.last_reason().find("P_PV") != std::string::npos);
    }

    // =================================================================
    // T44 陈旧降级：品质仍是 GOOD，但时标停住
    // =================================================================
    {
        const double sum = put_three(100.0, 50.0, -20.0);
        const double t0  = now_unix();
        EXPECT(agg.step(t0));
        EXPECT(get(EMS_P_LOAD) == sum);

        // 谁都没动过这三路 → 100 s 后必须判降级。
        // ★ 只看品质位的实现会在这里返回 true（三路品质都是 GOOD），
        //   而现场的表现就是「采集进程死了，EMS 还拿着最后一条数据在调度」。
        EXPECT(!agg.step(t0 + 100.0));
        EXPECT(get_quality(EMS_P_LOAD) == rtdb_quality::kUncertain);
        EXPECT(get(EMS_P_LOAD) == sum);
        EXPECT(agg.last_reason().find("未更新") != std::string::npos);
    }

    // =================================================================
    // T45 恢复：三路重新新鲜 → 回 GOOD，值跟着新值
    // =================================================================
    {
        const double sum2 = put_three(120.0, 60.0, -30.0);
        EXPECT(agg.step(now_unix()));
        EXPECT(get_quality(EMS_P_LOAD) == rtdb_quality::kGood);
        EXPECT(get(EMS_P_LOAD) == sum2);
        EXPECT(agg.last_reason() == "正常");
    }

    // =================================================================
    // T46 无光伏站：P_LOAD = P_GRID + P_BAT
    // =================================================================
    {
        StationAggregator nopv;
        nopv.attach(&g_h);
        StationAggregator::Config c2 = cfg;
        c2.has_pv = false;
        nopv.set_config(c2);

        set_pt(EMS_P_GRID, 400.0);
        set_pt(EMS_P_BAT,  -50.0);
        // P_PV 故意**不写**（站里没这只表）：若实现仍要求它，这里会红
        EXPECT(nopv.step(now_unix()));
        EXPECT(get(EMS_P_LOAD) == 350.0);
        EXPECT(get_quality(EMS_P_LOAD) == rtdb_quality::kGood);
    }

    // =================================================================
    // T47 下游口径：RtDbDeviceIO 读到 p_load = P_LOAD + 站用电
    // =================================================================
    {
        const double sum = put_three(300.0, 80.0, 20.0);
        EXPECT(agg.step(now_unix()));

        // 让整拍可信：STA.VALID = 1，量测 0..6 品质都 GOOD
        set_pt(EMS_STA_VALID, 1.0);
        set_pt(EMS_SOC, 0.55);
        set_pt(EMS_T_C, 25.0);
        set_pt(EMS_SOH, 1.0);

        RtDbDeviceIO io(&g_h);
        RealtimeSnapshot s;
        EXPECT(io.read_snapshot(now_unix(), s));
        // read_snapshot 把站用电折进负荷侧（既有口径，两条路一致）
        EXPECT(std::fabs(s.p_load_kw - (sum + EMS_POINT_DEFAULTS[EMS_CFG_STANDBY])) < 1e-9);
    }

    // =================================================================
    // T48 统计自洽
    // =================================================================
    {
        const StationAggregator::Stats& st = agg.stats();
        EXPECT(st.steps == st.published + st.degraded);
        EXPECT(st.skipped <= st.degraded);
        EXPECT(st.steps > 0);
    }

    std::cout << "---------------------------------------------------------\n";
    if (g_fail == 0) {
        std::cout << "  全部通过：" << g_pass << " 项断言\n";
        return 0;
    }
    std::cout << "  失败：" << g_fail << " 项 / 共 " << (g_pass + g_fail) << " 项\n";
    return 1;
}
