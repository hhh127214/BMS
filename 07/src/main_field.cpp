// =====================================================================
// 07/ —— 现场进程入口 main_field.cpp
//
//   定位：把「点表填好」这件事接到真实设备上。这是设备接入闭环的最后一块——
//   在这之前，平台能保存点表、13/ 能读到点表，但**控制进程起来仍然是仿真**。
//
//   为什么另起一个 main（而不是往 main.cpp 里加开关）：
//     本项目「一个进程一个 main」是既有惯例（13/main_probe.cpp、
//     P3/main_gateway.cpp 都如此）。main.cpp 是**演示程序**，加 --device 进去
//     会让"演示"与"现场运行"两种语义搅在一起，且演示程序的输出会被迫改变——
//     而"不传 --device 时行为与改造前一致"是本任务最硬的一条约束。
//
//   ★ 默认路径零变更（可执行判据，不是声称）：
//     不传 --device（或 --device sim）时，本程序调用 demo7::run_scenario7_demo()
//     —— 与 main.cpp / loop_demo.exe **同一份**代码（demo_scenario7.h）。
//     判据见 scripts/build_test_field.bat 的 T-F3：两程序输出直接 diff，
//     只允许 mean_cycle（每拍耗时，计时噪声）不同。
//
//   ★ 安全设计（现场第一次接进来的默认姿势必须是"只看不动"）：
//     · 默认 mode = 只读巡检：**不创建 EmsRuntime**，因此代码里根本不存在
//       能下发指令的路径。想下发必须显式 --control。
//     · 即使 --control，也先做一次「预读体检」：读不到可信数据就拒绝进入闭环
//       （除非 --force）。理由：连不上还把指令发出去，比连不上更糟。
//
//   ⚠ 已知缺口（诚实记录，勿当作已覆盖）：
//     · EmsRuntime 内部的 t_ 仍是**理想时间轴** i*dt，与真实墙钟会累积漂移。
//       --control 下本程序按墙钟 pacing（sleep_until），但 t_ 未换成墙钟基准。
//       长时间在线运行前必须先解决这个口径问题（已记入 #106 实时入库）。
//     · 现场策略参数（需量目标、变压器容量等）目前取代码默认值，未从配置读。
//       配置持久化属 19/ 的范围。
//
//   编译：见 scripts/build_field.bat
//     （需要 -I ../13/src 与 07/src/rtdb 的 ems_point_table.o + -lws2_32）
// =====================================================================

#include "field_args.h"          // 07/  命令行参数
#include "demo_scenario7.h"      // 07/  与 main.cpp 共用的演示体
#include "record_csv.h"          // 07/  现场实录 CSV 写出器（--record）

#include "device_io.h"           // 04/  IDeviceIO（算法只认这个接口）
#include "realtime_loop.h"       // 07/  控制闭环

#include "modbus_device_io.h"    // 13/  Modbus TCP 主站适配器
#include "modbus_point_map.h"    // 13/  点表加载与「来源」如实区分
#include "device_conn_conf.h"    // 13/  接入参数（配置通道②）

#include "meter645_device_io.h"  // 21/  DL/T645 主站适配器（只读关口电表）
#include "dlt645_tcp_link.h"     // 21/  TCP 透传链路

#include "rtdb_device_io.h"      // 07/src/rtdb  共享内存实时库适配器
#include "rtdb_mirror.h"         // 07/src/rtdb  采集值 → 实时库镜像（上端 104 的数据源）
#include "udef_table.h"          // 07/src/rtdb  UDEF 开放槽位的语义表（config/point-map/udef.csv）
#include "station_aggregator.h"  // 07/src/rtdb  站级汇聚（P_LOAD = P_GRID+P_PV+P_BAT）

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <string>
#include <thread>

using namespace ems;

namespace {

// ---------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------
double now_seconds() {
    return std::chrono::duration<double>(
               std::chrono::steady_clock::now().time_since_epoch()).count();
}

// Unix 墙钟秒（区别于 steady_clock 的单调秒）。
// --record 的 t_s 必须用这个：14/ live 导入按真实日期时间展示，
// 若用 steady_clock（从开机算起），时间戳会在每次重启后从 0 重新数，
// 与真实日期完全对不上。
double unix_now() {
    return std::chrono::duration<double>(
               std::chrono::system_clock::now().time_since_epoch()).count();
}

void banner(const std::string& s) {
    std::printf("\n============================================================\n");
    std::printf("  %s\n", s.c_str());
    std::printf("============================================================\n");
}

// 状态位压成一行。顺序刻意按「严重度」排：数据无效/离线在最前。
std::string status_brief(const DeviceStatus& s) {
    if (!s.data_valid)    return "数据无效";
    if (s.device_offline) return "设备离线";
    std::string r;
    if (s.pcs_fault)      r += "PCS故障;";
    if (!s.bms_comm_ok)   r += "BMS通信断;";
    if (!s.pcs_comm_ok)   r += "PCS通信断;";
    if (!s.meter_comm_ok) r += "电表通信断;";
    return r.empty() ? "正常" : r;
}

void print_limits(const DeviceLimits& l) {
    std::printf("  限值明细 : PCS 充/放 %.1f/%.1f kW | BMS %.1f/%.1f kW"
                " | 禁充=%s 禁放=%s | 变压器 %.1f kW | 需量 %.1f kW\n",
                l.pcs_rated_chg_kw, l.pcs_rated_dis_kw,
                l.bms_chg_limit_kw, l.bms_dis_limit_kw,
                l.bms_chg_forbidden ? "是" : "否",
                l.bms_dis_forbidden ? "是" : "否",
                l.transformer_capacity_kw, l.d_target_kw);
}

// ---------------------------------------------------------------------
// 只读巡检
//
//   ★ 本函数**不创建 EmsRuntime** —— 这是"不下发指令"的结构性保证，
//     不是靠 if 判断拦住的。runtime 不存在，就没有任何写设备的调用点。
// ---------------------------------------------------------------------
int drive_inspect(IDeviceIO& io, const field::Args& a, RtdbMirror* mir = nullptr,
                  StationAggregator* agg = nullptr,
                  const modbus::PointMap* pmap = nullptr) {
    const int steps = a.steps_or(10);
    std::printf("\n---- 只读巡检：%d 拍 × %.3f s ----\n", steps, a.dt);
    std::printf("  适配器   : %s\n", io.name());
    std::printf("  ★ 本模式不创建 EmsRuntime，代码里不存在能下发指令的路径。\n\n");

    // ---- 实录（--record）：只读巡检也写 ----
    //   ★ 2026-10-18 起才支持。此前 --record 只在 --control 分支里，
    //     于是"接上真实设备只看不动"跑得通、却**一行数据都不入库** ——
    //     平台侧页面全空，而现场看到的是一切的正常（读到了、数值对）。
    //     「接入后其他页面就该正常运行」这句话，卡的就是这一处。
    //   record 里的 state 记 INIT + reason 写明"只读巡检"：
    //     不能记成 RUNNING —— 那会让下游以为闭环在跑，而 p_cmd 恒为 0。
    record::RecordWriter rec;
    const bool recording = !a.record_path.empty();
    if (recording) {
        if (!rec.open(a.record_path)) {
            std::printf("\n[FAIL] 打不开实录文件 %s（检查目录是否存在、是否可写）\n",
                        a.record_path.c_str());
            return 3;
        }
        std::printf("  实录文件 : %s（20 列，与 10/ timeseries.csv 同构）\n",
                    a.record_path.c_str());
    }

    std::printf("  %-4s %10s %10s %10s %10s %8s  %s\n",
                "拍", "P_grid", "P_pv", "P_load", "P_bat", "SOC", "状态");

    RealtimeSnapshot snap;
    // 镜像用的限值缓存：read_limits() 会**真的发一次 Modbus 请求**，
    // 不能每拍调两次。每 10 拍刷一次（10 Hz 下 1 s）—— BMS 动态降功率
    // 是秒级事件，这个滞后足够，而通信开销只多 10%。
    DeviceLimits lim_cache;
    int ok_cnt = 0, invalid_cnt = 0, fail_streak = 0;
    const auto t_start = std::chrono::steady_clock::now();

    for (int i = 0; i < steps; ++i) {
        const bool r = io.read_snapshot(now_seconds(), snap);
        if (r) ++ok_cnt;
        const DeviceStatus st = io.read_status();
        if (!st.data_valid) ++invalid_cnt;

        // ★ 读失败就**不写实录**，连续 3 拍还没读到就退出。
        //   为什么：实录是平台的唯一数据来源。读失败照样写一行，
        //   写出来的是一行 0 值 —— 平台页面会显示"一切正常、负荷 0"，
        //   而现场其实一台设备都没连上。假数据比缺数据贵得多。
        fail_streak = r ? 0 : (fail_streak + 1);
        if (fail_streak >= 3) {
            std::printf("\n[FAIL] 连续 %d 拍没读到数据，退出（不写这些空拍）。\n", fail_streak);
            std::printf("  处置：① 设备是否上电、网线通不通（ping / 13\\build\\modbus_probe.exe）；\n");
            std::printf("        ② IP / 端口 / 从站号是否正确；\n");
            std::printf("        ③ 点表的表类型与地址是否与厂家手册一致。\n");
            rec.close();
            return 4;
        }

        std::printf("  %-4d %10.2f %10.2f %10.2f %10.2f %8.3f  %s\n",
                    i + 1, snap.p_grid_kw, snap.p_pv_kw, snap.p_load_kw,
                    snap.p_bat_actual_kw, snap.soc, status_brief(st).c_str());

        if (recording && r) {
            StepRecord row;
            row.t        = snap.timestamp > 0.0 ? snap.timestamp : now_seconds();
            row.state    = EmsState::kInit;   // 未进闭环
            row.p_load   = snap.p_load_kw;
            row.p_pv     = snap.p_pv_kw;
            row.p_grid   = snap.p_grid_kw;
            row.p_cmd    = 0.0;               // 只读：不存在下发值
            row.p_actual = snap.p_bat_actual_kw;
            row.soc      = snap.soc;
            row.temp     = snap.temperature_c;
            row.p_lower  = 0.0;
            row.p_upper  = 0.0;
            row.plan_target = 0.0;
            row.correction  = 0.0;
            row.clamped = row.safety_clip = row.state_gated = row.hold_last = false;
            int bits = 0;
            if (!st.bms_comm_ok)   bits |= 1;
            if (!st.pcs_comm_ok)   bits |= 2;
            if (!st.meter_comm_ok) bits |= 4;
            if (st.pcs_fault)      bits |= 8;
            if (st.device_offline) bits |= 16;
            row.fault_bits = bits;
            row.reason = "只读巡检（不下发指令）";
            rec.write(row, unix_now());
        }

        // ---- 实时库镜像（上端 IEC104 的数据源）----
        //   ★ 只在 r == true 时写：读失败还写一行 0，正是本文件一直在防的假数据。
        //   ★ cmd 传 nullptr：只读巡检不下发指令。写 CMD.P_BAT=0 会被调度
        //     读成"要求电池 0 kW"，与"没有指令"完全不是一回事。
        if (mir != nullptr && mir->is_open() && r) {
            if (i % 10 == 0) io.read_limits(lim_cache);
            RtdbMirror::Sample ms;
            ms.p_load = snap.p_load_kw;
            ms.p_pv   = snap.p_pv_kw;
            ms.p_bat  = snap.p_bat_actual_kw;
            ms.p_grid = snap.p_grid_kw;
            ms.soc    = snap.soc;
            ms.t_c    = snap.temperature_c;
            ms.soh    = snap.soh;
            mir->publish(ms, nullptr, st, lim_cache);
            // 开放词表：设备表若绑了 UDEF 槽，一并抄进去（没有就一行都不写）。
            // 三条判据在 RtdbMirror::publish_udef 里（绑没绑 / 可不可信 / 整拍有效）。
            if (pmap != nullptr) {
                mir->publish_udef(io, *pmap,
                                  st.data_valid ? rtdb_quality::kGood
                                                : rtdb_quality::kUncertain);
            }
        }

        // ---- 站级汇聚（--aggregate-station）----
        //   ★ 与上面那段**独立**：这里读的是 RT_DB 里别的进程写的 P_GRID / P_PV /
        //     P_BAT，不是本进程刚采的这台设备。所以本进程自己读失败（r == false）
        //     也照样走 —— 除非它确实是那三路之一，那就会因为时标停住而降级。
        if (agg != nullptr) agg->step(unix_now());

        if (i == 0) {
            DeviceLimits lim;
            io.read_limits(lim);
            if (a.verbose) print_limits(lim);
            std::printf("  限值刷新 : %s\n",
                        io.limits_are_live() ? "每拍读设备（live 适配器）"
                                             : "否（限值来自装配配置）");
        }
        if (i + 1 < steps) {
            std::this_thread::sleep_until(
                t_start + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                              std::chrono::duration<double>((i + 1) * a.dt)));
        }
    }

    rec.close();

    std::printf("\n  采集成功 : %d/%d 拍；品质无效 %d 拍\n", ok_cnt, steps, invalid_cnt);
    if (mir != nullptr) {
        const RtdbMirror::Stats& ms = mir->stats();
        std::printf("  实时库镜像: %s —— %ld 拍 · 写入 %ld 点 · 失败 %ld\n",
                    mir->is_open() ? "已写入 MEAS/STA/CFG（不写 CMD）" : "未接通",
                    ms.steps, ms.wrote, ms.failed);
    }
    if (agg != nullptr) {
        const StationAggregator::Stats& as = agg->stats();
        std::printf("  站级汇聚  : %ld 拍 · 算出 %ld · 降级 %ld（其中未算出过 %ld）"
                    " · 最近值 %.2f kW · %s\n",
                    as.steps, as.published, as.degraded, as.skipped,
                    agg->last_value(), agg->last_reason().c_str());
    }
    if (a.verbose) {
        const DeviceActuals ac = io.read_actuals();
        std::printf("  实际值   : P_bat %.2f kW | P_grid %.2f kW | SOC %.4f | 温度 %.2f ℃\n",
                    ac.p_bat_kw, ac.p_grid_kw, ac.soc, ac.temperature_c);
    }
    if (ok_cnt == 0) {
        std::printf("\n[FAIL] 一拍都没读到。检查设备是否在线、IP/端口/从站号是否正确，\n");
        std::printf("       以及点表的表类型与地址是否与厂家手册一致。\n");
        return 4;
    }
    std::printf("\n  结论：只读核对通过。确认上面的数值与现场实际一致后再加 --control。\n");
    return 0;
}

// ---------------------------------------------------------------------
// 闭环控制（会真的下发指令）
// ---------------------------------------------------------------------
int drive_control(IDeviceIO& io, const field::Args& a, RtdbMirror* mir = nullptr,
                  StationAggregator* agg = nullptr,
                  const modbus::PointMap* pmap = nullptr) {
    const int steps = a.steps_or(6000);

    // ---- 预读体检：读不到就不许下发 ----
    if (!a.force) {
        RealtimeSnapshot pre;
        const bool r = io.read_snapshot(now_seconds(), pre);
        const DeviceStatus st = io.read_status();
        std::printf("\n---- 预读体检 ----\n");
        std::printf("  读快照 : %s\n", r ? "成功" : "失败");
        std::printf("  品质位 : %s\n", st.data_valid ? "有效" : "无效");
        std::printf("  状态   : %s\n", status_brief(st).c_str());
        if (!r || !st.data_valid) {
            std::printf("\n[FAIL] 预读没拿到可信数据，**拒绝进入闭环**（一个指令都不会下发）。\n");
            std::printf("  为什么挡在这里：连不上还把指令发出去，是比连不上更糟的事——\n");
            std::printf("  指令一旦写进设备，执行机构就会动，而你还以为它在等数据。\n");
            std::printf("  处置：① 先去掉 --control 用只读模式确认能读到数据；\n");
            std::printf("        ② 确认 IP / 端口 / 从站号 / 点表 都正确；\n");
            std::printf("        ③ 确实要在无数据下空跑台架，再加 --force。\n");
            return 4;
        }
    }

    std::printf("\n---- 闭环控制：%d 拍 × %.3f s（按墙钟节拍）----\n", steps, a.dt);
    std::printf("  ★★ 本模式会向真实设备下发功率指令。适配器：%s\n", io.name());

    EmsRuntime rt;
    rt.attach_device(&io);            // ← 算法层不知道底下是 Modbus 还是 RT_DB
    rt.config().dt_s = a.dt;
    rt.apply_configs();

    if (a.verbose) {
        DeviceLimits lim;
        io.read_limits(lim);
        print_limits(lim);
        std::printf("  限值刷新 : %s\n",
                    io.limits_are_live() ? "每拍读设备（真机限值会变，如 BMS 动态降功率）"
                                         : "否（限值来自装配配置）");
    }

    // SOH 是慢变量（日变化 < 0.1%），StepRecord 里没有它 —— 启动时读一次。
    // 不每拍读：read_snapshot() 会真的发 Modbus 请求，为一天变不到 0.1% 的
    // 量付 10 Hz 的代价不值。
    double soh0 = 1.0;
    if (mir != nullptr && mir->is_open()) {
        RealtimeSnapshot pre_soh;
        if (io.read_snapshot(now_seconds(), pre_soh)) soh0 = pre_soh.soh;
        mir->set_soh(soh0);
    }

    const auto t_start = std::chrono::steady_clock::now();

    // ---- 现场实录（--record）：边跑边把每拍追加写 CSV ----
    //   列格式与 10/ 的 timeseries.csv 同构（20 列），但 t_s = Unix 墙钟秒、
    //   time = 完整日期时间（口径差异见 record_csv.h 顶部）。
    record::RecordWriter rec;
    if (!a.record_path.empty()) {
        if (!rec.open(a.record_path)) {
            std::printf("\n[FAIL] 打不开实录文件 %s（检查目录是否存在、是否可写）\n",
                        a.record_path.c_str());
            return 3;
        }
        std::printf("  实录文件 : %s（20 列，与 10/ timeseries.csv 同构）\n",
                    a.record_path.c_str());
    }

    // ---- 显式单循环（原来分 rt.run / --record 两条）----
    //   为什么合并：镜像与实录都取"这一拍的 StepRecord"，而 rt.run 的 hook
    //   在 step() **之前**调用，拿不到本拍结果。两条路径本来就用同一套
    //   sleep_until pacing，合并后连"第一拍前要不要空等一个 dt"也统一了
    //   （原来 run 路径会先空等一个 dt，record 路径不会）。
    for (int i = 0; i < steps; ++i) {
        const StepRecord r = rt.step(a.dt);
        if (!a.record_path.empty()) rec.write(r, unix_now());

        // ---- 实时库镜像：MEAS/STA/CFG + CMD ----
        //   这里写 CMD 不算越区：本进程同时兼任采集与控制，
        //   r.p_cmd / p_upper / p_lower 就是 EMS 这一拍的决定。
        if (mir != nullptr && mir->is_open()) {
            RtdbMirror::Sample ms;
            ms.p_load = r.p_load;
            ms.p_pv   = r.p_pv;
            ms.p_bat  = r.p_actual;
            ms.p_grid = r.p_grid;
            ms.soc    = r.soc;
            ms.t_c    = r.temp;
            ms.soh    = soh0;

            RtdbMirror::Command mc;
            mc.p_bat   = r.p_cmd;
            mc.p_upper = r.p_upper;
            mc.p_lower = r.p_lower;

            const DeviceStatus st_now = io.read_status();
            mir->publish(ms, &mc, st_now, rt.device_limits());
            // 开放词表：与只读路径同一套判据（见 RtdbMirror::publish_udef）
            if (pmap != nullptr) {
                mir->publish_udef(io, *pmap,
                                  st_now.data_valid ? rtdb_quality::kGood
                                                    : rtdb_quality::kUncertain);
            }
        }

        // ---- 站级汇聚 ----
        //   放在本拍镜像**之后**：本进程若正是三路中的某一路，先把本拍的真值
        //   写进去，汇聚器紧接着读到的就是这一拍（而不是上一拍）。
        //   ★ 顺序反过来会让 P_LOAD 恒定慢一拍，而慢一拍在负荷突变时就是
        //     一个 P_BAT 指令的相位差 —— 这种偏差在曲线上看不出来。
        if (agg != nullptr) agg->step(unix_now());

        if (i + 1 < steps) {
            std::this_thread::sleep_until(
                t_start + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                              std::chrono::duration<double>((i + 1) * a.dt)));
        }
    }
    rec.close();

    std::printf("\n  闭环指标：%s\n", rt.metrics().to_string().c_str());
    if (mir != nullptr) {
        const RtdbMirror::Stats& ms = mir->stats();
        std::printf("  实时库镜像: %s —— %ld 拍 · 写入 %ld 点 · 失败 %ld\n",
                    mir->is_open() ? "已写入 MEAS/STA/CFG + CMD" : "未接通",
                    ms.steps, ms.wrote, ms.failed);
    }
    if (agg != nullptr) {
        const StationAggregator::Stats& as = agg->stats();
        std::printf("  站级汇聚  : %ld 拍 · 算出 %ld · 降级 %ld（其中未算出过 %ld）"
                    " · 最近值 %.2f kW · %s\n",
                    as.steps, as.published, as.degraded, as.skipped,
                    agg->last_value(), agg->last_reason().c_str());
    }
    return 0;
}

// ---------------------------------------------------------------------
// 分支：Modbus TCP（EMS 为主站）
// ---------------------------------------------------------------------
int run_modbus(const field::Args& a) {
    // ---- 点表：显式 --map > 约定路径 > 内置默认表 ----
    std::string rep, used;
    modbus::MapSource src = modbus::MapSource::kBuiltin;

    if (!a.map_path.empty()) {
        if (!modbus::load_point_map_csv(a.map_path.c_str(), &rep)) {
            std::printf("\n[FAIL] 点表加载失败（--map %s）\n  原因：%s\n",
                        a.map_path.c_str(), rep.c_str());
            return 3;
        }
        src  = modbus::MapSource::kExplicit;
        used = a.map_path;
    } else if (!modbus::load_point_map_default(&rep, &src, &used)) {
        std::printf("\n[FAIL] 约定路径下的点表**非法**，拒绝启动。\n");
        std::printf("  原因：%s\n", rep.c_str());
        std::printf("  ★ 这里故意不退回内置表：否则「平台把表写错了」与「平台还没写表」\n");
        std::printf("    在现场表现完全一样，而前者会让人误以为配置已经生效。\n");
        std::printf("  处置：在 15/ 界面上重新保存一次点表，或用 --map 显式指定正确的文件。\n");
        return 3;
    }

    std::printf("  点表来源 : %s\n", modbus::map_source_name(src));
    if (!used.empty()) std::printf("  点表文件 : %s\n", used.c_str());
    std::printf("  点表点数 : %llu\n",
                static_cast<unsigned long long>(modbus::active_map().count));

    // ---- 版本号与内容指纹（v1.14）----
    //
    // 为什么要打印：现场最难查的一类故障是**换了表但没人换版本号** ——
    // 地址整体挪了，读回来的每个值都"看着正常"，只是全错。桥接层导出的
    // /pointmap.csv 头里写着 `# version:` 与 `# crc:`，以前加载器把它们当
    // 注释丢掉，程序一无所知。现在读出来、打出来，成为可核对的东西。
    //
    // 指纹与桥的 crc **不可比**（字段集不同），它只回答一个问题：
    // "这次加载进来的表，和上次那台机器上是同一份吗？" —— 一个 8 位十六进制数对完。
    {
        const modbus::PointMap& pm = modbus::active_map();
        if (pm.version[0] != '\0') {
            std::printf("  点表版本 : %s\n", pm.version);
        } else {
            std::printf("  点表版本 : （未声明 —— 该表没有 `# version:` 头）\n");
        }
        std::printf("  内容指纹 : %08x", static_cast<unsigned>(pm.fingerprint));
        if (pm.crc_claim[0] != '\0') {
            std::printf("   （文件声明 crc %s；两者算法不同，不必相等）", pm.crc_claim);
        }
        std::printf("\n");
    }
    std::printf("  设备地址 : %s:%d  从站号 %d\n", a.host.c_str(), a.port, a.unit);

    // ---- UDEF 开放槽位的语义表（config/point-map/udef.csv）----
    //
    // 它**不参与数据通路**：值照抄、槽位照写，语义只是给人看的。
    // 但没有它，界面上一列 `UDEF.07` 谁也不知道是什么量 —— 所以这里做两件事：
    //   ① 打印已声明的槽位（现场核对"这张表到底加了什么"）；
    //   ② 把"设备表绑了、语义表没声明"的槽位喊出来 —— 那才是排障时要命的
    //      情况，而它不会以任何形式表现为错误（值是好的、名字是对的）。
    //
    // 文件不存在 = 正常（没有自定义点的站是绝大多数）→ 不报错。
    // 文件存在但写错 = 拒绝启动：让"配置写错了"与"还没配"在行为上分开。
    {
        const std::string udir  = modbus::default_point_map_dir();
        const std::string upath = udir + "/udef.csv";
        ems::udef::Table udefs;
        std::string urep;
        const ems::udef::LoadResult lr = ems::udef::load(upath.c_str(), &udefs, &urep);
        if (lr == ems::udef::LoadResult::kBad) {
            std::printf("\n[FAIL] UDEF 语义表 %s 格式错误，拒绝启动。\n", upath.c_str());
            std::printf("  原因：%s\n", urep.c_str());
            std::printf("  为什么拦在这里：坏表若被当成「没有自定义点」跑，现场会看到\n");
            std::printf("  一串 UDEF.xx 却有值 —— 谁也不知道那些数是什么，而系统不报错。\n");
            return 3;
        }
        if (lr == ems::udef::LoadResult::kOk && !udefs.empty()) {
            std::printf("  UDEF 声明 : %llu 个槽位（%s）\n",
                        static_cast<unsigned long long>(udefs.n), upath.c_str());
            const std::size_t kMaxShow = 8;
            for (std::size_t i = 0; i < udefs.n && i < kMaxShow; ++i) {
                const ems::udef::Entry& e = udefs.e[i];
                std::printf("              UDEF.%02d = %s%s%s%s\n", e.slot,
                            e.label.c_str(),
                            e.unit.empty() ? "" : " / ",
                            e.unit.c_str(),
                            e.ioa > 0 ? "" : "（不上送 104）");
            }
            if (udefs.n > kMaxShow) {
                std::printf("              …… 其余 %llu 个见文件\n",
                            static_cast<unsigned long long>(udefs.n - kMaxShow));
            }
        }

        // 一致性：本表绑了哪些 UDEF 槽？有没有没声明的？
        std::string undeclared;
        std::size_t n_udef = 0;
        const modbus::PointMap& pm0 = modbus::active_map();
        for (std::size_t r = 0; r < pm0.count; ++r) {
            const std::size_t idx = pm0.items[r].index;
            if (!ems_is_udef_point(static_cast<int>(idx))) continue;
            ++n_udef;
            const int slot = static_cast<int>(idx) - EMS_UDEF_BEGIN + 1;
            if (udefs.find(slot) == nullptr) {
                if (!undeclared.empty()) undeclared += "、";
                undeclared += "UDEF." + (slot < 10 ? std::string("0") : std::string()) +
                              std::to_string(slot);
            }
        }
        if (n_udef > 0) {
            std::printf("             本表绑定 UDEF 槽 %llu 个\n",
                        static_cast<unsigned long long>(n_udef));
        }
        if (!undeclared.empty()) {
            std::printf("\n  [WARN] 本表绑定了 %s，但 %s 里没有声明它们是什么量。\n",
                        undeclared.c_str(), upath.c_str());
            std::printf("         值照常采集与镜像，但界面 / 报表只会显示槽位号。\n");
            std::printf("         处置：在 udef.csv 里加一行  slot,label,unit,ioa,scale,note\n");
        }
    }

    ModbusDeviceIO::Config cfg;
    cfg.host       = a.host;
    cfg.port       = static_cast<std::uint16_t>(a.port);
    cfg.unit_id    = static_cast<std::uint8_t>(a.unit);
    cfg.timeout_ms = a.timeout_ms;   // 来自 --timeout（或接入参数文件的 timeout_ms）
    ModbusDeviceIO io(cfg);

    // ---- 实时库镜像（--mirror-rtdb）----
    //   为什么放在这里、而不是在 simproc 里再起一个写入进程：
    //   RT_DB 的纪律是「一个进程一条连接」，同一个值也只该有一个写入者。
    //   让采集进程顺手发布，就不存在「两个进程写同一批点、谁后写谁赢」。
    RtdbMirror mir;
    RtdbMirror* m = nullptr;
    if (a.mirror_rtdb) {
        std::string why;
        if (mir.open(&why)) {
            m = &mir;
            // ★ v1.12：告诉镜像器「本表管哪些站级点」。
            //   设备级点表（华为 PCS 19 行、电表 2 行）里没有别的设备的量，
            //   无条件写全 7 个站级量就会把光伏/电表进程刚写的真值覆盖成 0，
            //   而且两边都不报错。整站 32 点表 → 掩码全 1，行为逐位不变。
            // ★ v1.13：掩码宽度 = 点表总数（72），不再按 kBindingCount（32）。
            //   多出来的两段是 EXT（32..39，本类永不写）与 UDEF（40..71，
            //   由 put_udef 单独走）。掩码必须能表达"本表绑没绑 UDEF.07" —
            //   否则"没绑"与"绑了但没读到"在写入侧不可区分，会被顺手写成 0。
            bool mapped[EMS_POINT_COUNT] = {false};
            std::size_t nMapped = 0, nUdef = 0;
            for (std::size_t i = 0; i < static_cast<std::size_t>(EMS_POINT_COUNT); ++i) {
                mapped[i] = modbus::is_mapped(i);
                if (mapped[i]) {
                    ++nMapped;
                    if (ems_is_udef_point(static_cast<int>(i))) ++nUdef;
                }
            }
            mir.set_mapped(mapped, static_cast<std::size_t>(EMS_POINT_COUNT));
            std::printf("  实时库镜像: 已接通（写 MEAS/STA/CFG%s）\n",
                        a.control ? " + CMD" : "，不写 CMD");
            std::printf("             本表绑定 %llu / %llu 个站级点（未绑定的不写，"
                        "避免覆盖其它设备进程的值）\n",
                        static_cast<unsigned long long>(nMapped),
                        static_cast<unsigned long long>(modbus::kBindingCount));
            if (nUdef > 0) {
                std::printf("             其中 UDEF 开放槽 %llu 个"
                            "（语义见 config/point-map/udef.csv）\n",
                            static_cast<unsigned long long>(nUdef));
            }
        } else {
            // 不阻断采集：现场"先起采集、后起实时库初始化器"是常见顺序。
            // 但必须喊出来 —— 否则上端 104 一直发初值，而链路和点表都看着正常。
            std::printf("\n[WARN] 实时库镜像未接通：%s\n", why.c_str());
            std::printf("  影响：上端 IEC104 的 MEAS.* 会停在初值（0 / 50%% / 25℃），\n");
            std::printf("        而链路与点表看起来都正常。\n");
            std::printf("  处置：确认 rtdb_initializer.exe 已常驻，再重启本进程。\n\n");
        }
    }

    // ---- 站级汇聚（--aggregate-station）----
    //   ★ 唯一写入者纪律：本表若已绑定 MEAS.P_LOAD，本进程自己就是 P_LOAD 的
    //     来源，再开汇聚就是"两个进程写同一个点、谁后写谁赢"—— 拒绝启动。
    //     这一条不是保险，是**结构性**的：设备级表（PCS/PV/电表）都不会绑 P_LOAD，
    //     整站 32 点表一定会绑 —— 于是"该开的没开 / 不该开的开了"两种情况
    //     都不会静默通过。
    StationAggregator agg;
    StationAggregator* aggp = nullptr;
    if (a.aggregate_station) {
        // ★ 先判"该不该开"（配置错误），再判"开不开得起来"（RT_DB 在不在）。
        //   顺序反了的话，段没起时给出的提示是"先起初始化器"，而真正的问题
        //   是这张表根本不该开汇聚 —— 人会照着提示去起初始化器，然后还是错。
        if (modbus::is_mapped(EMS_P_LOAD)) {
            std::printf("\n[FAIL] 本点表**已经绑定了 MEAS.P_LOAD**，不能再兼任站级汇聚。\n"
                        "  为什么拒：一个值只该有一个写入者。本表带 P_LOAD 说明它就是"
                        "这个点的来源，\n"
                        "  再加汇聚会出现两个进程写同一个点 —— 谁后写谁赢，而两边都不报错。\n"
                        "  处置：① 按台采集（每台一份设备表，都不含 P_LOAD），只让其中一台带\n"
                        "           --aggregate-station；或 ② 去掉 --aggregate-station。\n");
            return 3;
        }
        if (m == nullptr) {
            std::printf("\n[FAIL] --aggregate-station 需要实时库镜像已接通，"
                        "但 --mirror-rtdb 打不开 RT_DB。\n"
                        "  处置：先起 rtdb_initializer（07\\build\\ems_rt_db_init.exe），"
                        "再重启本进程。\n");
            return 3;
        }
        StationAggregator::Config ac;
        ac.stale_s = a.agg_stale_s;
        ac.has_pv  = !a.agg_no_pv;
        agg.set_config(ac);
        agg.attach(mir.handle());
        aggp = &agg;
        std::printf("  站级汇聚 : %s\n", agg.describe().c_str());
        std::printf("             ★ 本进程是 MEAS.P_LOAD 的**唯一写入者**"
                    "（其余设备进程都不绑这个点）\n");
    }

    // 传本进程的点表：开放词表要按它遍历"本表绑了哪些 UDEF 槽"。
    // 不用全局 active_map() —— 一个进程可以装多张表（多设备复用一个 exe），
    // 拿全局表会把别台设备的槽位也抄进来。
    const modbus::PointMap& pm = io.point_map();
    return a.control ? drive_control(io, a, m, aggp, &pm)
                     : drive_inspect(io, a, m, aggp, &pm);
}

// ---------------------------------------------------------------------
// 分支：DL/T645-2007 电表（EMS 为主站，经串口服务器 TCP 透传）
//
//   ★ 只读通道：645 电表没有"接收功率指令"的语义，--control 在
//     field_args.h 的解析层已被拒，这里**必然**走 drive_inspect。
//     这一点不靠"运行到 drive_control 里才写失败"来拦 —— 到那时
//     现场看到的是"写失败"，像通信故障，其实是装错了通道。
//
//   ★ 点表不是 CSV：645 的 EMS 点 ↔ DI 绑定是代码常量
//     （21/src/meter645_point_map.h，默认只有 EMS_P_GRID ← 0x02030000），
//     因为一块电表能答出什么由协议附录 A.2 决定，不是现场能"配"出来的。
//     启动时先跑 self_check_map，把"绑定表被改坏"拦在连接之前。
// ---------------------------------------------------------------------
int run_dlt645(const field::Args& a) {
    const meter645::MapCheck mc = meter645::self_check_map();
    std::printf("  绑定自检 : %s（检查了 %d 行）\n",
                mc.total == 0 ? "通过" : "**不一致**", mc.checked);
    if (mc.total != 0) {
        std::printf("\n[FAIL] 645 点表绑定自检未通过：索引越界=%d 点名不符=%d "
                    "DI未知=%d 重复绑定=%d\n"
                    "  绑定表是代码常量（meter645_point_map.h），它坏了说明 21/ 或\n"
                    "  07/ 的点表被改过而映射没跟上 —— 先修表再连现场。\n",
                    mc.index_out_of_range, mc.name_mismatch,
                    mc.di_unknown, mc.dup_index);
        return 3;
    }

    dlt645::Address meter;
    if (!meter.from_string(a.meter_addr)) {
        // 解析层已校验"12 位数字"，走到这里说明校验被绕过 —— 按编程错误处理。
        std::printf("\n[FAIL] 电表地址「%s」无法解析（应为 12 位十进制数字）\n",
                    a.meter_addr.c_str());
        return 3;
    }

    std::printf("  透传网关 : %s:%d\n", a.host.c_str(), a.port);
    std::printf("  电表地址 : %s\n", meter.to_string().c_str());
    std::printf("  绑定关系 : EMS_P_GRID ← DI 0x02030000（瞬时总有功功率）\n");
    std::printf("  ★ 本通道只有关口功率一路量测；快照里 SOC/P_BAT 恒 0\n");
    std::printf("    （= 没有值，不是读到 0），有效性见状态行的「电表通信」位。\n");

    dlt645::TcpLink link(a.host, static_cast<unsigned short>(a.port));
    if (!link.open()) {
        std::printf("\n[FAIL] 连不上透传网关 %s:%d。\n", a.host.c_str(), a.port);
        std::printf("  处置：① 网关是否上电、IP/端口是否正确；\n");
        std::printf("        ② 想先验证程序本身，用 21\\build\\sim_tcp_server.exe 起一台仿真表。\n");
        return 4;
    }

    dlt645::MasterOptions opt;
    opt.timeout_ms = a.timeout_ms;
    Meter645DeviceIO io(&link, meter, opt);

    // 只读巡检（结构保证：control 在解析层已被拒）
    return drive_inspect(io, a);
}

// ---------------------------------------------------------------------
// 分支：共享内存实时库
// ---------------------------------------------------------------------
int run_rtdb(const field::Args& a) {
    RtDbDeviceIO io;
    if (!io.open_owned(nullptr)) {
        std::printf("\n[FAIL] 打不开共享内存实时库（RT_DB）。\n");
        std::printf("  可能原因：① 段还没建 —— 先跑一次 07\\build\\ems_rt_db_init.exe\n");
        std::printf("           ② 设备侧采集进程没在跑（段由先创建者建立）\n");
        std::printf("           ③ 权限不足（Windows 下需同一登录会话）\n");
        return 3;
    }

    const int bad = io.self_check();
    std::printf("  点表自检 : 共享内存 vs 编译期点表 —— %s\n",
                bad == 0 ? "完全一致"
                         : ("**不一致 " + std::to_string(bad) + " 点**").c_str());
    if (bad != 0) {
        std::printf("  ★ 不一致意味着：设备侧写的点与算法读的点**错位**，读到的值会整体偏。\n");
        std::printf("    先别急着控制 —— 核对两边的点表版本（07/src/rtdb/ems_point_table.h）。\n");
    }

    return a.control ? drive_control(io, a) : drive_inspect(io, a);
}

}  // namespace

// ---------------------------------------------------------------------
// 接入参数（配置通道②）：命令行没给目标时，读接入参数文件
//
// 为什么要有这一步：客户在 15/ 界面上填完 IP，如果还要人工把同一串参数
// 再敲一遍到命令行，那么"界面写的"和"实际连的"就是两份可以互相不一致的
// 真相 —— 而两边都不会报错。让端侧直接读平台写下的那份，两边就只有一个来源。
//
// ★ 多设备（v1.6）两种读法：
//   --conn <path>  显式指定这一台的 `<设备号>.conn` —— 按台采集时用这个
//                   （14/ 起 N 个进程，每个带自己的 --conn 与 --map）
//   不给           读 active.conn（主表快照）—— 单台/老部署行为不变
//
// 返回 0 = 可以继续；非 0 = 已打印原因，直接以该值退出。
// ---------------------------------------------------------------------
int resolve_modbus_target(field::Args& a) {
    if (a.device != field::DeviceKind::kModbus) return 0;

    if (!a.host.empty()) {
        std::printf("  接入参数 : 命令行指定（%s:%d 从站 %d）\n",
                    a.host.c_str(), a.port, a.unit);
        return 0;
    }

    modbus::DeviceConn c;
    std::string rep, used;
    modbus::ConnLoad s;

    if (!a.conn_path.empty()) {
        // 显式指定的那一台：不存在 / 非法都直接失败，**不回落** active.conn ——
        // 回落到主表等于"以为在采 A，实际在采 B"，而屏幕上一切正常。
        used = a.conn_path;
        s = modbus::load_device_conn_path(a.conn_path, &c, &rep);
        if (s == modbus::ConnLoad::kMissing) {
            std::printf("\n[FAIL] 指定的接入参数文件不存在：%s\n"
                        "  处置：确认设备号拼写与 config\\point-map\\ 下的文件名一致"
                        "（文件名 stem 必须逐字等于 device_id），\n"
                        "        或在 15/ 界面重新保存一次该设备的接入参数。\n",
                        a.conn_path.c_str());
            return 3;
        }
    } else {
        s = modbus::load_device_conn_default(&c, &rep, &used);
    }

    if (s == modbus::ConnLoad::kInvalid) {
        std::printf("\n[FAIL] 接入参数文件**非法**，拒绝启动：\n"
                    "  %s\n"
                    "  ★ 这里**故意不退回默认地址** —— 静默回退会让\n"
                    "    「平台把参数写错了」与「平台还没写参数」表现一致，\n"
                    "    而前者会让人以为配置生效了、实际连的是另一台设备。\n"
                    "  处置：修正 %s，或在 15/ 界面重新保存接入参数，\n"
                    "        或用 --host 显式指定目标。\n",
                    rep.c_str(), used.c_str());
        return 3;
    }

    if (s == modbus::ConnLoad::kMissing) {
        std::printf("\n[FAIL] --device modbus 需要一个目标地址，但两处都没有给：\n"
                    "  ① 命令行 --host <设备IP>\n"
                    "  ② 接入参数文件（%s —— 当前不存在）\n"
                    "  处置：在 15/ 界面「设备接入配置」里填好 IP / 端口 / 从站号并保存，\n"
                    "        平台会原子写出上面那个文件；或用 --host 显式指定。\n"
                    "  想先探一下端口通不通：\n"
                    "        13\\build\\modbus_probe.exe --host <ip> --port <n>\n",
                    used.c_str());
        return 3;
    }

    if (!c.enabled) {
        std::printf("\n[FAIL] 平台把该设备标记为**未启用**（enabled=0），拒绝启动：\n"
                    "  %s\n  %s\n"
                    "  ★ 不自动降级去连它 —— 「未启用」是一个明确的意图，\n"
                    "    不该被「命令行没给参数」悄悄改写。\n"
                    "  处置：在 15/ 界面启用它，或用 --host 显式指定目标。\n",
                    used.c_str(), modbus::format_device_conn(c).c_str());
        return 3;
    }

    // ★ 用 conn_target_host/port()，**不要**用 c.host / c.port。
    //   v1.5 给接入参数加了「形态」（real/sim），形态决定实际连哪个地址：
    //     real → host:port（现场设备）   sim → sim_host:sim_port（设备替身）
    //   这里原来直接取 c.host —— 于是平台把形态切成 sim 之后，
    //   `13/` 的探针连的是替身、`07/` 的主站却还在连真机地址：
    //   两处各解析一次，静默漂移，而两边都不报错。
    a.host       = modbus::conn_target_host(c);
    a.port       = modbus::conn_target_port(c);
    a.unit       = c.unit_id;
    a.timeout_ms = c.timeout_ms;
    std::printf("  接入参数 : %s ← %s\n",
                a.conn_path.empty() ? "约定路径(active.conn)" : "按台指定", used.c_str());
    std::printf("             设备号 %s\n", c.device_id.c_str());
    std::printf("             %s\n", modbus::format_device_conn(c).c_str());
    if (modbus::conn_is_sim(c)) {
        std::printf("             ★ 形态是模拟源：本进程连的是**设备替身**，"
                    "不是现场装置（已登记的真实地址 %s:%d 本次不用）\n",
                    c.host.c_str(), c.port);
    }
    // 平台配的 poll_period_ms 是**采样节奏**，本进程的 --dt 是**控制周期** ——
    // 两者语义不同（多久采一次 vs 多久算一次），所以这里只报出来，不拿它改 --dt。
    std::printf("             （平台配的采样节奏 %d ms 仅作参考，控制周期仍由 --dt 决定）\n",
                c.poll_period_ms);
    return 0;
}

// =====================================================================
int main(int argc, char** argv) {
    field::Args a;
    std::string err;
    const char* exe = (argc > 0) ? argv[0] : nullptr;

    if (!field::parse_args(argc, argv, a, err)) {
        std::printf("[FAIL] 参数错误：%s\n\n", err.c_str());
        std::printf("%s", field::usage_text(exe).c_str());
        return 2;
    }
    if (a.help) {
        std::printf("%s", field::usage_text(exe).c_str());
        return 0;
    }

    // ★★ 默认路径：与演示程序**同一份代码**，输出逐字节一致。
    //    这是「不传 --device 时行为零变更」的落点，改动前请先看 demo_scenario7.h 顶部。
    if (a.device == field::DeviceKind::kSim) {
        return demo7::run_scenario7_demo();
    }

    banner("07/ 现场进程 —— 设备接入");
    std::printf("  设备来源 : %s\n", field::device_kind_name(a.device));
    std::printf("  运行模式 : %s\n", a.control
                    ? "闭环控制（★ 会向设备下发功率指令）"
                    : "只读巡检（不下发任何指令）");
    std::printf("  控制周期 : %.3f s   拍数：%d\n", a.dt, a.steps_or(a.control ? 6000 : 10));

    // 先补接入参数（可能填上 host/port/unit），再校验目标齐不齐
    const int rc = resolve_modbus_target(a);
    if (rc != 0) return rc;
    if (!field::validate_target(a, err)) {
        std::printf("\n[FAIL] %s\n", err.c_str());
        return 2;
    }

    if (a.device == field::DeviceKind::kModbus) return run_modbus(a);
    if (a.device == field::DeviceKind::kDlt645) return run_dlt645(a);
    return run_rtdb(a);
}
