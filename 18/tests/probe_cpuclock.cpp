// =====================================================================
// 探针：process_cpu_us() 的**分辨率**到底够不够测单拍（µs 级）？
//
// 为什么必须先测这个：D3 的一条候选修法是把 SLA-S3 从墙钟口径换成
// **进程 CPU 时间**口径 —— CPU 时间剔除了"被 OS 挂起等待别的进程"，
// 正好能消掉负载下的抬升（实测负载 12 进程时 S3 从 7.85 涨到 17.35 µs）。
//
// 但这条修法成立的前提是 process_cpu_us() 够细。Windows 的
// GetProcessTimes 若按系统 tick（15.6 ms）更新，那么用它测几 µs 的
// 一段代码，读数只会是 0 或 15600 —— 完全不可用。
// 在改判据之前先把这件事测实，免得做出一个"看起来更科学、实际是噪声"的口径。
//
// 判据：连续两次调用的差值里，**非零差值的最小值**就是实际分辨率。
// =====================================================================
#include <cstdio>
#include <vector>
#include <algorithm>
#include <cmath>

#include "../src/perf_clock.h"

using namespace ems::perf;

int main() {
    // ① 空转两次调用：差值 = 调用本身的开销 + 分辨率
    std::vector<double> d;
    d.reserve(20000);
    for (int i = 0; i < 20000; ++i) {
        const double a = process_cpu_us();
        const double b = process_cpu_us();
        d.push_back(b - a);
    }
    std::sort(d.begin(), d.end());
    const double min_d = d.front();
    const double med_d = d[d.size() / 2];
    // 最小的非零差值 ≈ 分辨率
    double min_pos = 0.0;
    for (double v : d) {
        if (v > 1e-9) { min_pos = v; break; }
    }
    std::printf("① 空转相邻调用差值:  min=%.3f  最小非零=%.3f  中位=%.3f  max=%.3f  (us)\n",
                min_d, min_pos, med_d, d.back());

    // ② 一段已知很短的计算（约 1~5 us），看 CPU 时间能不能分辨它
    //    用 20 万次浮点乘加，墙钟应落在 µs 级
    std::vector<double> wall, cpu;
    wall.reserve(2000);
    cpu.reserve(2000);
    volatile double sink = 0.0;
    for (int i = 0; i < 2000; ++i) {
        const double w0 = now_us();
        const double c0 = process_cpu_us();
        double acc = 1.0;
        for (int k = 0; k < 200000; ++k) acc = acc * 1.0000001 + 0.5;
        sink = acc;
        const double c1 = process_cpu_us();
        const double w1 = now_us();
        cpu.push_back(c1 - c0);
        wall.push_back(w1 - w0);
    }
    auto stat = [](std::vector<double> v, const char* nm) {
        std::sort(v.begin(), v.end());
        const double nz = [&] {
            for (double x : v) if (x > 1e-9) return x;
            return 0.0;
        }();
        std::printf("   %-5s min=%9.3f  最小非零=%9.3f  中位=%9.3f  max=%9.3f  (us)\n",
                    nm, v.front(), nz, v[v.size() / 2], v.back());
    };
    std::printf("② 20 万次浮点乘加（墙钟应为几十 us 级）:\n");
    stat(wall, "wall");
    stat(cpu, "cpu");

    // ③ 结论判据
    const bool usable = (min_pos > 0.0 && min_pos < 50.0);
    std::printf("\n结论: process_cpu_us() 分辨率 ≈ %.3f us → %s\n",
                min_pos,
                usable ? "**可用**（<50 us，能分辨单拍级代码）"
                       : "**不可用**（>=50 us 或恒 0，不能用于逐拍口径）");
    return usable ? 0 : 1;
}
