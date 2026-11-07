// =====================================================================
// 13/ — 独立进程的 Modbus TCP 假从站（C++ 版，零第三方依赖）
//
// 为什么单独出一个进程（而不是复用 13/tests 里的 FakeModbusSlave 夹具）：
//   完善点清单 C1 要的是**跨进程**闭环实测 ——
//   「平台/07/ 进程」与「从站」必须是两个进程、通过真 socket 通信，
//   回读还得由**第三方观测者**来做（判据原话：以量测为准，非 execute 返回值）。
//   测试夹具里的从站跑在被测进程**内部**，它自己报的寄存器值不算独立证据。
//
// 用法：
//   fake_slave.exe --port 15020 [--hold-ms 60000]
//   启动后监听 127.0.0.1:<port>，寄存器初值与 13/tests 的 fill_nominal() 同一口径，
//   这样 07/ 的 --control 预读体检能过（读到可信数据才允许进闭环）。
//
// ★ 与 test_modbus_device_io.cpp 的 fill_nominal 必须保持一致：
//   两处是同一套"设备侧现状"，不一致会让"单测绿、端到端红"这类假象出现。
// =====================================================================
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <thread>
#include <chrono>
#include <limits>

#include "fake_modbus_slave.h"
#include "modbus_point_map.h"

using namespace ems::modbus;
using test::FakeModbusSlave;

namespace {

void slave_set_point(FakeModbusSlave& s, std::size_t idx, double v) {
    const PointBinding& b = kBindings[idx];
    if (b.table == Table::kInputReg) {
        std::uint16_t regs[64] = {0};
        for (std::size_t i = 0; i < 64; ++i) regs[i] = s.ir(i);
        encode_point(b, v, regs, 64, nullptr, 0);
        for (std::size_t i = 0; i < 64; ++i) s.set_ir(i, regs[i]);
    } else if (b.table == Table::kHoldingReg) {
        std::uint16_t regs[64] = {0};
        for (std::size_t i = 0; i < 64; ++i) regs[i] = s.hr(i);
        encode_point(b, v, regs, 64, nullptr, 0);
        for (std::size_t i = 0; i < 64; ++i) s.set_hr(i, regs[i]);
    } else if (b.table == Table::kDiscreteInput) {
        bool bits[64] = {false};
        for (std::size_t i = 0; i < 64; ++i) bits[i] = s.di(i);
        encode_point(b, v, nullptr, 0, bits, 64);
        for (std::size_t i = 0; i < 64; ++i) s.set_di(i, bits[i]);
    }
}

// 与 13/tests/test_modbus_device_io.cpp 的 fill_nominal() 同一口径
void fill_nominal(FakeModbusSlave& s) {
    slave_set_point(s, EMS_P_LOAD,  380.0);
    slave_set_point(s, EMS_P_PV,    150.0);
    slave_set_point(s, EMS_P_BAT,   -50.0);
    slave_set_point(s, EMS_P_GRID,  232.0);
    slave_set_point(s, EMS_SOC,     0.55);
    slave_set_point(s, EMS_T_C,     27.5);
    slave_set_point(s, EMS_SOH,     0.98);

    slave_set_point(s, EMS_CFG_CAP_KWH,   1000.0);
    slave_set_point(s, EMS_CFG_MAX_CHG,    200.0);
    slave_set_point(s, EMS_CFG_MAX_DIS,    200.0);
    slave_set_point(s, EMS_CFG_BMS_CHG_LIM, 180.0);
    slave_set_point(s, EMS_CFG_BMS_DIS_LIM, 190.0);
    slave_set_point(s, EMS_CFG_TR_KVA,     250.0);
    slave_set_point(s, EMS_CFG_D_TARGET,   250.0);
    slave_set_point(s, EMS_CFG_TAU_S,        3.0);
    slave_set_point(s, EMS_CFG_RAMP_KW_S,   50.0);
    slave_set_point(s, EMS_CFG_STANDBY,      2.0);
    slave_set_point(s, EMS_CFG_ETA_CHG,     0.96);
    slave_set_point(s, EMS_CFG_ETA_DIS,     0.96);
    slave_set_point(s, EMS_CFG_SOC_MIN,     0.05);
    slave_set_point(s, EMS_CFG_SOC_MAX,     0.95);

    slave_set_point(s, EMS_STA_BMS,   1.0);
    slave_set_point(s, EMS_STA_PCS,   1.0);
    slave_set_point(s, EMS_STA_METER, 1.0);
    slave_set_point(s, EMS_STA_FAULT, 0.0);
    slave_set_point(s, EMS_STA_OFFLINE, 0.0);
    slave_set_point(s, EMS_STA_VALID, 1.0);
    slave_set_point(s, EMS_STA_BMS_CHG_FORBID, 0.0);
    slave_set_point(s, EMS_STA_BMS_DIS_FORBID, 0.0);
}

// ---------------------------------------------------------------------
// 「跟随」：把收到的指令回灌成量测，模拟一台**真的会动**的 PCS
//
// 为什么要它：没有 --follow 时从站是静态的 —— 指令写进来了，但 MEAS.P_BAT
//   永远是 fill_nominal 灌的那个值。那样的实测只能证明「③ 写生效」，
//   证明不了「④ 设备跟随」。而闭环的定义是
//       EMS 下发 → 设备动作 → 下一拍量测看到动作 → EMS 据此再决策
//   缺了最后半段，误差指标（mean_err）会永远很大，看上去像"闭环没收敛"，
//   实际是**从站不动**。这两种失败长得很像，必须靠 --follow 分开。
//
// 为什么用轮询而不是给 FakeModbusSlave 加写回调：
//   fake_modbus_slave.h 是 13/ 三个测试共用的夹具，改它会动到既有基线；
//   而"跟随"只是**本进程**的一个演示行为，不该由夹具承担。轮询在主线程做，
//   夹具一行不改 —— 代价是有最多一个轮询周期（20 ms）的滞后，可以接受。
//
// 字序一律走 kBindings[]，**不写死**：点表里 MEAS.P_BAT 刻意用低字在前、
// CMD.* 用高字在前，写死就等于把这个陷阱绕过去，测出来的"绿"是假的。
// ---------------------------------------------------------------------
double follow_tick(FakeModbusSlave& s) {
    std::uint16_t hr[64] = {0};
    for (std::size_t i = 0; i < 64; ++i) hr[i] = s.hr(i);

    double cmd = 0.0;
    const DecodeError e = decode_point(kBindings[EMS_CMD_P_BAT], hr, 64, nullptr, 0, &cmd);
    if (e != DecodeError::kNone) return std::numeric_limits<double>::quiet_NaN();

    // 回灌到量测：设备按指令动作（理想执行机构，无惯性无损耗）
    s.set_ir_f32(kBindings[EMS_P_BAT].address,
                 static_cast<float>(cmd), kBindings[EMS_P_BAT].word_order);
    return cmd;
}

} // namespace

int main(int argc, char** argv) {
    std::uint16_t port = 15020;
    int hold_ms = 60000;
    bool follow = false;
    for (int i = 1; i < argc; ++i) {
        if (std::strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
            port = (std::uint16_t)std::atoi(argv[++i]);
        } else if (std::strcmp(argv[i], "--hold-ms") == 0 && i + 1 < argc) {
            hold_ms = std::atoi(argv[++i]);
        } else if (std::strcmp(argv[i], "--follow") == 0) {
            follow = true;
        }
    }

    FakeModbusSlave::Options opt;
    opt.port = port;
    FakeModbusSlave slave;
    if (!slave.start(opt)) {
        std::fprintf(stderr, "[FAIL] 假从站起不来（端口 %u 被占？）\n", port);
        return 1;
    }
    fill_nominal(slave);
    // ★ 打端口到 stdout：驱动脚本靠这一行知道连哪个端口（比约定固定端口可靠）
    std::printf("SLAVE_PORT=%u\n", slave.port());
    std::printf("SLAVE_FOLLOW=%d\n", follow ? 1 : 0);
    std::fflush(stdout);

    if (follow) {
        const auto deadline = std::chrono::steady_clock::now()
                            + std::chrono::milliseconds(hold_ms);
        while (std::chrono::steady_clock::now() < deadline) {
            follow_tick(slave);
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
    } else {
        std::this_thread::sleep_for(std::chrono::milliseconds(hold_ms));
    }
    return 0;
}
