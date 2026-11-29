// =====================================================================
// 11/ — 设备侧进程的真实模式：Modbus TCP 主站（13/）轮询设备 → 写 RT_DB
//
// 与 DeviceSideSim（进程内物理模型仿真）**同一份 publish_all 结构**，
// 但数据源从 MemoryDeviceIO 换成 ModbusDeviceIO：
//   · 每拍读 RT_DB 的 CMD 区（EMS 下行指令）→ ModbusDeviceIO::write_command 下发 PCS
//   · 每拍 ModbusDeviceIO::read_snapshot 拉取设备数据（MEAS/STA/CFG）
//     → 经 RtDbPointWriter 发布进共享内存（跳过 CMD/EXT 区）
//
// 设计约束（与 DeviceSideSim 一致，见 integration_runner.h）：
//   · 设备侧只写 MEAS/STA/CFG，只读 CMD；EXT 归网关，绝不碰。
//   · 故障由真实设备上报（STA.*_COMM_OK / STA.PCS_FAULT / STA.OFFLINE），
//     本类不复现 --fault 剧本 —— 真实模式下注入故障是伪行为。
//
// 为什么单独一个类而不是改 DeviceSideSim：
//   仿真路径（MemoryDeviceIO）已锁定，零变更风险最高；真实路径是注入式
//   替换（IDeviceIO 思想），放独立类互不污染，main_device.cpp 按 --device
//   开关二选一。默认仍是 sim。
//
// 编译：header-only，随 main_device.cpp 一起编。需要 -I ../13/src；
//   Windows（MinGW）下还要链接 -lws2_32（ModbusDeviceIO 走 WinSock2，
//   见 13/src/modbus_tcp_client.h:29）。build.bat 已含该链接；Linux 用 libc socket。
// =====================================================================

#pragma once

#include "integration_runner.h"   // RtDbPointWriter / DevFaultWindow / rt_db_handle_t
                                  // EMS_* 常量 / EMS_POINT_COUNT / EMS_EXT_BEGIN / rtdb_quality
#include "modbus_device_io.h"     // 13/ ModbusDeviceIO（IDeviceIO 的现场实现）

#include <iomanip>
#include <sstream>
#include <vector>

namespace ems {

// =====================================================================
// 真实设备侧：Modbus TCP 主站 ↔ 共享内存
// =====================================================================
class DeviceSideModbus {
public:
    struct Stats {
        int    steps          = 0;
        int    cmd_observed   = 0;     // 观测到 EMS 指令变化的拍数
        int    scans          = 0;     // 成功发起的扫描次数
        int    partial_scans  = 0;     // 有分块失败的扫描数
        int    block_fails    = 0;     // 分块请求失败次数（线/网关/从站地址）
        int    decode_fails   = 0;     // 解码/字序失败次数（映射表配错）
        int    writes         = 0;     // 下发成功次数
        int    write_failures = 0;     // 下发失败次数
        int    encode_failures= 0;     // 编码失败（上层给了非法/NaN 指令）
        int    stale_points   = 0;     // 末拍不可信点数
        int    reconnects     = 0;     // 重连尝试次数（链路抖动时持续增长）
        bool   connected      = false; // 末拍是否连上设备
    };

    // cfg：ModbusDeviceIO 连接配置（host/port/unit_id/timeout...）
    // script：真实模式下被忽略（故障来自设备上报）；保留形参以保持与 sim 同签名。
    DeviceSideModbus(rt_db_handle_t* h, ModbusDeviceIO::Config cfg,
                     std::vector<DevFaultWindow> script = {})
        : w_(h), modbus_(std::move(cfg)) {
        (void)script;
        // 首次连接尝试；失败也无妨，auto_reconnect 会按节奏（reconnect_interval_ms）
        // 在后续每拍重试。构造期先发一次尝试，让早期日志能报出连接状态。
        modbus_.connect();
        publish_all(0.0);   // 连接后第一件事：把全表初值（此刻全 0、quality=bad）发布进段
    }

    // 一拍。顺序即契约：读指令 → 下发设备 → 拉取设备数据 → 发布 RT_DB。
    void step(double t, double dt) {
        (void)dt;

        // ① 读 EMS 指令（CMD 区，设备侧只读不写）
        double cmd = 0.0, lo = 0.0, hi = 0.0;
        long   q   = 0;
        w_.read(EMS_CMD_P_BAT,   &cmd, &q);
        w_.read(EMS_CMD_P_UPPER, &lo,  &q);
        w_.read(EMS_CMD_P_LOWER, &hi,  &q);

        if (std::fabs(cmd - last_cmd_kw_) > 1e-9) ++st_.cmd_observed;
        last_cmd_kw_ = cmd;

        // ② 下发指令到设备（PCS）。未连上时 write_command 内部按节奏重试，
        //   不抛异常、不静默丢指令：失败计数由 ModbusDeviceIO 记（write_failures）。
        PowerCommand pc;
        pc.p_bat_cmd_kw = cmd;
        pc.p_upper      = lo;
        pc.p_lower      = hi;
        modbus_.write_command(pc);

        // ③ 拉取设备数据（触发一次 scan：输入寄存器 + 保持寄存器 + 离散输入）
        //    数据落在 modbus_ 内部缓存，供 publish_all 读取。
        RealtimeSnapshot snap{};
        modbus_.read_snapshot(t, snap);

        // ④ 发布全部设备点到 RT_DB（MEAS/STA/CFG；跳过 CMD/EXT）
        publish_all(t);

        // 统计（取 ModbusDeviceIO 诊断，供联调报告与判据）
        st_.scans          = modbus_.scans();
        st_.partial_scans  = modbus_.partial_scans();
        st_.block_fails    = modbus_.block_fails();
        st_.decode_fails   = modbus_.decode_fails();
        st_.writes         = modbus_.writes();
        st_.write_failures = modbus_.write_failures();
        st_.encode_failures= modbus_.encode_failures();
        st_.stale_points   = modbus_.stale_points();
        st_.reconnects     = modbus_.reconnects();
        st_.connected      = modbus_.is_connected();

        ++st_.steps;
    }

    // 把缓存里的设备点发布进共享内存。
    // 角色边界：CMD.* 三点属于 EMS 的下行区；EXT.* 属于网关（A3.2 起）—— 都不触碰。
    // 质量位由 point_valid() 合成：所在分块本拍成功 且 该点解码成功 = GOOD，否则 BAD。
    void publish_all(double t) {
        (void)t;
        for (std::size_t i = 0; i < static_cast<std::size_t>(EMS_POINT_COUNT); ++i) {
            if (i >= static_cast<std::size_t>(EMS_CMD_P_BAT) &&
                i <= static_cast<std::size_t>(EMS_CMD_P_LOWER)) {
                continue;   // 设备侧不写 CMD 区
            }
            if (i >= static_cast<std::size_t>(EMS_EXT_BEGIN)) {
                continue;   // 设备侧不写 EXT 区（A3.2 起：EXT 归网关 RtDbExtWriter）
            }
            if (i >= modbus::active_binding_count()) {
                continue;   // 非设备总线点（安全边界：不在映射表里的点绝不瞎写）
            }
            const long quality = modbus_.point_valid(i) ? rtdb_quality::kGood
                                                        : rtdb_quality::kBad;
            // 用 public 的 cached(i)（与 private value(i) 同源：按设备点 index 取
            // cache_，index 空间与 RT_DB 设备点 0..31 对齐），避免越权访问 private。
            // step() 里已先调 read_snapshot()（其内部 scan() 刷新 cache_），此处读到的是
            // 本拍最新采集值。
            w_.write(i, modbus_.cached(i), quality);
        }
    }

    const Stats& stats() const { return st_; }

    std::string report_text() const {
        std::ostringstream os;
        os << std::fixed << std::setprecision(2);
        os << "设备侧（真实 Modbus）联调报告（Modbus TCP 主站 → 共享内存）\n";
        os << "  拍数            " << st_.steps << "\n";
        os << "  指令变化拍数    " << st_.cmd_observed << "\n";
        os << "  连接状态        " << (st_.connected ? "已连" : "未连") << "\n";
        os << "  扫描次数        " << st_.scans << "\n";
        os << "  部分成功扫描    " << st_.partial_scans << "\n";
        os << "  分块失败        " << st_.block_fails << "（线/网关/从站地址问题）\n";
        os << "  解码失败        " << st_.decode_fails << "（映射表字序/编码配错）\n";
        os << "  下发成功/失败   " << st_.writes << " / " << st_.write_failures << "\n";
        os << "  编码失败        " << st_.encode_failures << "（上层给了 NaN/非有限指令）\n";
        os << "  末拍不可信点数  " << st_.stale_points << "\n";
        os << "  重连次数        " << st_.reconnects << "\n";
        os << "  角色边界        设备侧只写 MEAS/STA/CFG（CMD/EXT 不碰）✔\n";
        return os.str();
    }

private:
    RtDbPointWriter  w_;
    ModbusDeviceIO   modbus_;
    Stats            st_{};
    double           last_cmd_kw_ = 0.0;
};

} // namespace ems
