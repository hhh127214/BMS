// =====================================================================
// 11/ 联调进程 3：实时数据导出器（RT_DB -> 实录 CSV，供 14/ LiveEngine 尾随入库）
//
// 复用 EmsSideApp 的 step() 产出 StepRecord，按 07/record_csv.h 的 19 列
// 格式写出（与 10/ write_timeseries_csv 逐列同构，14/ 的 CSV_MAP 直接吃）。
//
// 关键纪律：本进程**只读 RT_DB + 本地算策略**，不再写回 RT_DB 的 CMD 区，
// 避免与 supervisor 拉起的 ems_side（也在读同一段、也在算策略）产生双写冲突。
// 它只是把"已经在板内跑着的实时数据"周期性导出成 CSV，让平台层能尾随入库。
//
// 用法：ems_record [--dt 1.0] [--steps N] [--speed K] --record <csv>
// =====================================================================

#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

#include "integration_runner.h"
#include "record_csv.h"   // ems::record::RecordWriter（07/src，header-only）

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <string>
#include <thread>
#include <chrono>

static double unix_now() {
    return static_cast<double>(std::time(nullptr));
}

int main(int argc, char** argv) {
    int    steps  = 864000;   // 默认跑 10 天（≈LiveEngine 上限），生产可 Ctrl-C
    double dt     = 1.0;      // 1 Hz 尾随节拍（与 LiveEngine DEFAULT_DT_S 对齐）
    double speed  = 1.0;
    std::string record_path;

    for (int i = 1; i < argc; ++i) {
        const std::string a = argv[i];
        if (a == "--steps" && i + 1 < argc)       steps = std::atoi(argv[++i]);
        else if (a == "--dt" && i + 1 < argc)     dt = std::atof(argv[++i]);
        else if (a == "--speed" && i + 1 < argc)  speed = std::atof(argv[++i]);
        else if (a == "--record" && i + 1 < argc) record_path = argv[++i];
    }

    // 连接已由 rtdb_initializer 建好的共享内存段
    rt_db_handle_t h{};
    bool connected = false;
    for (int retry = 0; retry < 40 && !connected; ++retry) {
        connected = rt_db_init(&h, nullptr);
        if (!connected) {
            std::printf("[REC] waiting for RT_DB segment (retry %d)...\n", retry);
            std::fflush(stdout);
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
        }
    }
    if (!connected) {
        std::fprintf(stderr, "[REC] FAIL: cannot connect RT_DB segment "
                             "(run rtdb_initializer first)\n");
        return 1;
    }

    ems::EmsSideApp::Config cfg;
    cfg.dt_s      = dt;
    cfg.log_every = 1;
    ems::EmsSideApp app(&h, cfg);

    // A3.2：外部设定（调度遥调）—— 网关写 EXT 区，EMS 侧每拍从这里读。
    app.rt().set_ext_source(
        [&h](int idx, double& v) -> bool {
            long q = 0;
            struct timespec ts{};
            return rt_db_get_value(&h, static_cast<std::size_t>(idx), &v, &q, &ts);
        },
        /*stale_s=*/30.0);

    // 等设备侧先把全表（含 CFG.* 一次侧参数）发布进段
    if (!app.wait_for_device(15.0)) {
        std::fprintf(stderr, "[REC] FAIL: device side not publishing "
                             "(run device_side first)\n");
        rt_db_cleanup(&h);
        return 1;
    }
    if (app.io().self_check() != 0) {
        std::fprintf(stderr, "[REC] FAIL: point table mismatch in segment "
                             "(device side not ready?)\n");
        rt_db_cleanup(&h);
        return 1;
    }

    ems::record::RecordWriter rec;
    const bool recording = !record_path.empty();
    if (recording && !rec.open(record_path)) {
        std::fprintf(stderr, "[REC] FAIL: cannot open record %s\n",
                     record_path.c_str());
        rt_db_cleanup(&h);
        return 1;
    }

    std::printf("[REC] recording to %s @ %.3f s, %d steps (speed %.2fx)\n",
                recording ? record_path.c_str() : "(none)", dt, steps, speed);
    std::fflush(stdout);

    {
        ems::Pacing pacer(dt, speed);
        for (int i = 0; i < steps; ++i) {
            const ems::StepRecord sr = app.step(dt);
            if (recording) rec.write(sr, unix_now());
            pacer.wait();
        }
    }

    rec.close();
    rt_db_cleanup(&h);
    std::printf("[REC] done\n");
    return 0;
}
