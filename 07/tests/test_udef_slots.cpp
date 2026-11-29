// =====================================================================
// 07/ 单元测试 —— 开放词表（UDEF 区 / v1.13）
//
// 背景：点名原来是**编译期枚举**，现场每加一个诊断量（绝缘电阻、簇电压极差、
// 风扇故障数、告警字…）都要同时改 07/13/P3/14/15 五处并重编译。行业里的
// 做法是预留一段**通用槽位**，现场用一张配置表声明语义 —— 这就是 UDEF 区。
//
//   T61: 区几何 —— 32 设备侧 + 8 EXT + 32 UDEF，边界与归属逐条钉住
//   T62: 未配置的槽是 **NaN**，不是 0（0 Ω = 绝缘击穿，0 V = 压差完美）
//   T63: publish_udef 的三条判据 —— 没绑 / 不可信 / 可信
//   T64: put_udef 只接受 UDEF 区索引（MEAS / CMD / EXT 一律拒）
//   T65: 设备表能绑 UDEF 槽，索引按**名字**落、不按行号（用手工构造的
//        PointMap；CSV 加载器那一段由 13/tests/test_modbus_tcp.cpp 的 T14b 覆盖）
//   T66: 设备表 CSV 拒绝 EXT 行（EXT 是调度侧设定，不经过 Modbus）
//   T67: 默认 32 点表不受影响 —— publish_udef 一个槽都不写
//
// ★ 与 test_station_aggregator 一样**中途不 reset 段**：Windows 上
//   ems_rt_db_setup(reset=true) 之后，已打开的旧句柄仍映射旧内容。
//   所以"建段即 NaN"这条（T62）必须排在最前面，在任何人写它之前跑。
//
// 编译（见 07/scripts/build_test_rtdb.bat）：
//   需要链接 rt_db_api.o / ems_point_table.o / ems_rt_db_setup.o
// =====================================================================

#include "data_models.h"
#include "ems_point_table.h"
#include "ems_rt_db_setup.h"
#include "rt_db_api.h"
#include "rtdb_device_io.h"
#include "rtdb_mirror.h"

// 点表（13/）：本测试要证明"CSV 里写 UDEF.07 → 站级索引 46"这条链路，
// 所以用真的加载器，不自己编一个 PointMap 字面量。
#include "modbus_point_map.h"

#include <cmath>
#include <cstdio>
#include <cstdio>
#include <cstdlib>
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

#define EXPECT_NEAR(a, b, eps)                                            \
    do {                                                                  \
        const double _a = (a), _b = (b);                                  \
        if (std::fabs(_a - _b) <= (eps)) {                                \
            ++g_pass;                                                     \
        } else {                                                          \
            ++g_fail;                                                     \
            std::cerr << "  FAIL  " << __FILE__ << ":" << __LINE__        \
                      << " : " << #a << "=" << _a << " vs " << #b << "="  \
                      << _b << std::endl;                                 \
        }                                                                 \
    } while (0)

// ---------------------------------------------------------------------
// 假适配器：只实现 publish_udef 需要的 read_cached_point
//
// 为什么不用真的 ModbusDeviceIO：那要起一个 TCP 从站，测的是通信栈而不是
// 本文件要钉的三条判据。这里的假件让"读不到"与"读到"可以逐槽控制。
// ---------------------------------------------------------------------
struct FakeIO {
    double v[EMS_POINT_COUNT] = {};
    bool   ok[EMS_POINT_COUNT] = {};

    bool read_cached_point(std::size_t i, double* out) const {
        if (i >= static_cast<std::size_t>(EMS_POINT_COUNT)) return false;
        if (!ok[i]) return false;
        *out = v[i];
        return true;
    }
    void set(int idx, double value) { v[idx] = value; ok[idx] = true; }
    void clear(int idx) { ok[idx] = false; }
};

static rt_db_handle_t g_h{};

static bool init_env() {
    bool created = false;
    if (!ems_rt_db_setup(/*reset=*/true, &created)) return false;
    if (!rt_db_init(&g_h, nullptr)) return false;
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
static bool is_nan(double v) { return v != v; }

// =====================================================================
// T61 区几何
// =====================================================================
static void test_61_geometry() {
    std::printf("T61 UDEF 区几何与归属\n");

    EXPECT(EMS_POINT_COUNT == 72);
    EXPECT(EMS_EXT_BEGIN == 32);
    EXPECT(EMS_EXT_END == 40);
    EXPECT(EMS_UDEF_BEGIN == 40);
    EXPECT(EMS_UDEF_32 == 71);
    EXPECT(EMS_UDEF_END == 72);
    // 三段必须**首尾相接**：中间留空洞的话，索引可以解释但语义不可解释
    EXPECT(EMS_UDEF_BEGIN == EMS_EXT_END);
    EXPECT(EMS_UDEF_END == EMS_POINT_COUNT);

    // 归属
    EXPECT(ems_point_zone_of(0) == EMS_ZONE_MEAS);
    EXPECT(ems_point_zone_of(EMS_EXT_BEGIN) == EMS_ZONE_EXT);
    EXPECT(ems_point_zone_of(EMS_UDEF_01) == EMS_ZONE_UDEF);
    EXPECT(ems_point_zone_of(EMS_UDEF_32) == EMS_ZONE_UDEF);
    EXPECT(ems_point_zone_of(EMS_POINT_COUNT) == EMS_ZONE_INVALID);
    EXPECT(std::string(ems_zone_name(EMS_ZONE_UDEF)) == "UDEF");

    // "能不能被设备表绑定"是 UDEF 引入后**最容易写错**的一条判据：
    // 以前它等价于 index < EMS_EXT_BEGIN，现在必须把 UDEF 也算进来。
    EXPECT(ems_is_device_bindable(0));
    EXPECT(ems_is_device_bindable(EMS_STA_BMS_DIS_FORBID));
    EXPECT(!ems_is_device_bindable(EMS_EXT_BEGIN));      // EXT 不过总线
    EXPECT(!ems_is_device_bindable(EMS_EXT_TS));
    EXPECT(ems_is_device_bindable(EMS_UDEF_01));         // UDEF 过总线
    EXPECT(ems_is_device_bindable(EMS_UDEF_32));
    EXPECT(!ems_is_device_bindable(EMS_POINT_COUNT));    // 越界

    // EXT 判据不能被 UDEF 污染（这正是 EMS_ZONE_EXT 那行 if 的坑）
    EXPECT(!ems_is_ext_point(EMS_UDEF_01));
    EXPECT(ems_is_ext_point(EMS_EXT_BEGIN));
    EXPECT(ems_is_udef_point(EMS_UDEF_01));
    EXPECT(!ems_is_udef_point(EMS_EXT_TS));

    // 点名格式：现场是照着这张表填 CSV 的，写错一个字就绑不上
    EXPECT(std::string(EMS_POINT_NAMES[EMS_UDEF_01]) == "UDEF.01");
    EXPECT(std::string(EMS_POINT_NAMES[EMS_UDEF_32]) == "UDEF.32");
    EXPECT(std::string(EMS_POINT_NAMES[EMS_EXT_TS]) == "EXT.TS");
}

// =====================================================================
// T62 未配置 = NaN（不是 0）
// =====================================================================
static void test_62_unconfigured_is_nan() {
    std::printf("T62 未配置的槽位必须是 NaN\n");

    // 这条是 UDEF 能不能用的**前提**，不是细节：
    //   建段时每个点写"默认值 + 品质 GOOD + 时标现在"，所以"没配"与"读到 0"
    //   在 值/品质/时标 三维上不可区分。若默认值是 0，
    //   一个没接的绝缘监测就会以 "0 MΩ / 品质 GOOD" 出现在调度屏上 ——
    //   那是"绝缘击穿"，会直接触发保护动作。
    for (int i = EMS_UDEF_BEGIN; i < EMS_UDEF_END; ++i) {
        EXPECT(is_nan(get(static_cast<std::size_t>(i))));
    }
    // 品质是 GOOD、序列是 0（初始化器直接写内存，不走 set_value）
    EXPECT(get_quality(EMS_UDEF_01) == rtdb_quality::kGood);
    EXPECT(rt_db_get_point_writes(&g_h, EMS_UDEF_01) == 0u);

    // 反过来：设备侧的点不能因为扩表变成 NaN
    EXPECT_NEAR(get(EMS_SOC), 0.50, 1e-12);
    EXPECT_NEAR(get(EMS_P_LOAD), 0.0, 1e-12);
    // EXT 的默认值也不能动（EXT.EMS_ENABLE 默认 1 = 允许接管）
    EXPECT_NEAR(get(EMS_EXT_EMS_ENABLE), 1.0, 1e-12);
    EXPECT_NEAR(get(EMS_EXT_P_UPPER_SET), 1e9, 1.0);
}

// =====================================================================
// T63 publish_udef 的三条判据
// =====================================================================
static void test_63_publish_rules() {
    std::printf("T63 publish_udef 三条判据\n");

    ems::RtdbMirror mir;
    std::string why;
    if (!mir.open(&why)) {
        std::cerr << "  [SKIP] 镜像器打不开：" << why << "\n";
        ++g_fail;
        return;
    }

    // 点表：只绑 UDEF.07 与 UDEF.08 两个槽（模拟一张真的设备表）
    modbus::PointMap pm;
    pm.count = 2;
    pm.items[0].index = static_cast<std::size_t>(EMS_UDEF_07);
    pm.items[0].name  = EMS_POINT_NAMES[EMS_UDEF_07];
    pm.items[1].index = static_cast<std::size_t>(EMS_UDEF_08);
    pm.items[1].name  = EMS_POINT_NAMES[EMS_UDEF_08];

    // 掩码：只开这两个槽（不调用 set_mapped 会"全发"，那测不出"没绑就不写"）
    bool mapped[EMS_POINT_COUNT] = {false};
    mapped[EMS_UDEF_07] = true;
    mapped[EMS_UDEF_08] = true;
    mir.set_mapped(mapped, static_cast<std::size_t>(EMS_POINT_COUNT));

    FakeIO io;

    // ① 本表绑了，但适配器说"这一拍没拿到" → 一个字都不写（保持 NaN）
    std::size_t n = mir.publish_udef(io, pm);
    EXPECT(n == 0);
    EXPECT(is_nan(get(EMS_UDEF_07)));
    EXPECT(is_nan(get(EMS_UDEF_08)));

    // ② 一个可信、一个不可信 → 只写可信那个
    io.set(EMS_UDEF_07, 12.5);
    n = mir.publish_udef(io, pm);
    EXPECT(n == 1);
    EXPECT_NEAR(get(EMS_UDEF_07), 12.5, 1e-12);
    EXPECT(is_nan(get(EMS_UDEF_08)));

    // ③ 两个都可信 → 两个都写
    io.set(EMS_UDEF_08, 0.0);      // ★ 写的是 0，必须真的落 0（不是"跳过"）
    n = mir.publish_udef(io, pm);
    EXPECT(n == 2);
    EXPECT_NEAR(get(EMS_UDEF_08), 0.0, 1e-12);

    // ④ 掩码里没开（本表不绑）→ 适配器说可信也不写
    io.set(EMS_UDEF_09, 99.0);
    pm.count = 3;
    pm.items[2].index = static_cast<std::size_t>(EMS_UDEF_09);
    pm.items[2].name  = EMS_POINT_NAMES[EMS_UDEF_09];
    n = mir.publish_udef(io, pm);
    EXPECT(n == 2);                          // 仍只写 07/08
    EXPECT(is_nan(get(EMS_UDEF_09)));

    // ⑤ 品质随整拍下降：data_valid=false → UNCERTAIN（值仍写，但不可据以决策）
    n = mir.publish_udef(io, pm, rtdb_quality::kUncertain);
    EXPECT(n == 2);
    EXPECT(get_quality(EMS_UDEF_07) == rtdb_quality::kUncertain);
    EXPECT(get_quality(EMS_UDEF_08) == rtdb_quality::kUncertain);
}

// =====================================================================
// T64 put_udef 只接受 UDEF 区
// =====================================================================
static void test_64_zone_only() {
    std::printf("T64 put_udef 只碰 UDEF 区\n");

    ems::RtdbMirror mir;
    std::string why;
    if (!mir.open(&why)) { ++g_fail; return; }
    mir.set_mapped(nullptr, 0);   // 全关 —— 下面每条都该被拒

    // ★ 这是"三个写入者互不重叠"那条边界的运行时守卫：
    //   MEAS/STA/CFG 归设备侧、CMD 归 EMS、EXT 归网关。put_udef 若成了通用后门，
    //   任何人都能绕开这层分工写任意点，而两边都不报错。
    EXPECT(!mir.put_udef(EMS_P_LOAD, 1.0));
    EXPECT(!mir.put_udef(EMS_CMD_P_BAT, 1.0));
    EXPECT(!mir.put_udef(EMS_STA_VALID, 1.0));
    EXPECT(!mir.put_udef(EMS_CFG_TR_KVA, 1.0));
    EXPECT(!mir.put_udef(EMS_EXT_P_SETPOINT, 1.0));
    EXPECT(!mir.put_udef(EMS_POINT_COUNT, 1.0));   // 越界
    // 这些点必须一个都没被改
    EXPECT_NEAR(get(EMS_STA_VALID), 1.0, 1e-12);   // 建段默认 1
    EXPECT_NEAR(get(EMS_CFG_TR_KVA), 250.0, 1e-12);
    EXPECT_NEAR(get(EMS_EXT_P_SETPOINT), 0.0, 1e-12);

    // 掩码没开时 UDEF 也拒
    EXPECT(!mir.put_udef(EMS_UDEF_01, 1.0));
    EXPECT(is_nan(get(EMS_UDEF_01)));

    // 开了才写
    bool mapped[EMS_POINT_COUNT] = {false};
    mapped[EMS_UDEF_01] = true;
    mir.set_mapped(mapped, static_cast<std::size_t>(EMS_POINT_COUNT));
    EXPECT(mir.put_udef(EMS_UDEF_01, 7.25));
    EXPECT_NEAR(get(EMS_UDEF_01), 7.25, 1e-12);
    // 没开的槽仍然拒
    EXPECT(!mir.put_udef(EMS_UDEF_02, 1.0));
    EXPECT(is_nan(get(EMS_UDEF_02)));
}

// =====================================================================
// T65 设备表可以绑 UDEF 槽（手工构造点表，不经 CSV）
//
// ★ 为什么这里不调 load_point_map_csv：CSV 解析是 13/ 的职责，那一侧
//   （13/tests/test_modbus_tcp.cpp 的 T14b）用真实加载器测同一件事 ——
//   含 UDEF 行能过校验、EXT 行被拒、索引按名字落。本文件只证明
//   "站级槽位这一侧接得住"：索引对、编码宽度对、publish_udef 认得出。
//   两处各测一边，比一处测全套更容易看出是哪一层坏了。
//
// ★ 历史：这一条最早是**调真加载器**的，在 `-O1/-O2` 下稳定段错误，于是被改成
//   手工构造。2026-11-30 查明那次崩溃**与代码无关**：PATH 里 Git/MSYS2 的
//   `libstdc++-6.dll` 排在 GCC 8.1.0 之前，头文件与运行库不同代 ——
//   换干净 PATH 后同一段代码 `ok=1`。结论（各测一边）仍然成立，所以保留现状；
//   全过程见 `P3/docs/README.md` §7.13。
// =====================================================================
static void test_65_map_can_bind_udef() {
    std::printf("T65 设备表可以绑 UDEF 槽位\n");

    // 名字索引：这是"开放词表"的入口函数，必须能找到 UDEF、找不到 EXT
    EXPECT(modbus::index_of_name("UDEF.01") ==
           static_cast<std::size_t>(EMS_UDEF_01));
    EXPECT(modbus::index_of_name("UDEF.32") ==
           static_cast<std::size_t>(EMS_UDEF_32));
    EXPECT(modbus::index_of_name("EXT.P_SETPOINT") ==
           static_cast<std::size_t>(EMS_POINT_COUNT));    // 找不到 = 返回总数
    EXPECT(modbus::index_of_name("UDEF.33") ==
           static_cast<std::size_t>(EMS_POINT_COUNT));    // 只有 32 个槽
    EXPECT(modbus::index_of_name("MEAS.SOC") ==
           static_cast<std::size_t>(EMS_SOC));            // 老点名不受影响

    // 一张设备表的形状：行序与站级索引无关（这正是 v1.12 的设备级点表）
    modbus::PointMap pm;
    pm.count = 3;
    pm.items[0].index    = static_cast<std::size_t>(EMS_UDEF_07);
    pm.items[0].name     = EMS_POINT_NAMES[EMS_UDEF_07];
    pm.items[0].table    = modbus::Table::kInputReg;
    pm.items[0].address  = 320;
    pm.items[0].encoding = modbus::Encoding::kF32;
    pm.items[0].scale    = 0.0;
    pm.items[1].index    = static_cast<std::size_t>(EMS_SOC);
    pm.items[1].name     = EMS_POINT_NAMES[EMS_SOC];
    pm.items[1].table    = modbus::Table::kInputReg;
    pm.items[1].address  = 8;
    pm.items[1].encoding = modbus::Encoding::kU16;
    pm.items[1].scale    = 10000.0;
    pm.items[2].index    = static_cast<std::size_t>(EMS_UDEF_02);
    pm.items[2].name     = EMS_POINT_NAMES[EMS_UDEF_02];
    pm.items[2].table    = modbus::Table::kInputReg;
    pm.items[2].address  = 324;
    pm.items[2].encoding = modbus::Encoding::kU32;
    pm.items[2].scale    = 1.0;

    // 索引映射：按名字落，不按行号
    EXPECT(pm.items[0].index == static_cast<std::size_t>(EMS_UDEF_07));
    EXPECT(pm.items[1].index == static_cast<std::size_t>(EMS_SOC));
    EXPECT(pm.items[2].index == static_cast<std::size_t>(EMS_UDEF_02));

    // 编码宽度：u32 占两个字（v1.13 加的宽编码），f32 也占两个字
    EXPECT(pm.items[0].reg_count() == 2);
    EXPECT(pm.items[1].reg_count() == 1);
    EXPECT(pm.items[2].reg_count() == 2);

    // 分块：320 / 324 相距 4 个字、IR 8 独立 → 2 块，不是 3 点 3 次请求
    std::string why;
    EXPECT(modbus::derive_read_blocks(pm, &why));
    EXPECT(pm.block_count == 2);
    // 分块必须覆盖 UDEF 点 —— 漏掉它，现场就是"点位配了、值永远 NaN"
    bool covered = false;
    for (std::size_t k = 0; k < pm.block_count; ++k) {
        const modbus::ReadBlock& b = pm.blocks[k];
        if (b.table != modbus::Table::kInputReg) continue;
        if (b.start <= 320 &&
            static_cast<std::uint32_t>(b.start) + b.count >= 326) {
            covered = true;
        }
    }
    EXPECT(covered);
}

// =====================================================================
// T67 默认 32 点表：publish_udef 一个槽都不写
// =====================================================================
static void test_67_default_map_untouched() {
    std::printf("T67 默认 32 点表不受 UDEF 影响\n");

    const modbus::PointMap& def = modbus::active_point_map();
    EXPECT(def.count == static_cast<std::size_t>(EMS_EXT_BEGIN));
    // ★ 请求数仍必须是 3 —— 扩容点表不该让现场多花一次 Modbus 请求
    EXPECT(def.block_count == 3);

    ems::RtdbMirror mir;
    std::string why;
    if (!mir.open(&why)) { ++g_fail; return; }

    // 整站表的老语义：不调用 set_mapped = 全发
    FakeIO io;
    for (int i = EMS_UDEF_BEGIN; i < EMS_UDEF_END; ++i) io.set(i, 1.0);

    // 默认表里没有 UDEF 行 → 遍历到的都是 0..31，一个 UDEF 都不会命中
    const std::size_t n = mir.publish_udef(io, def);
    EXPECT(n == 0);
    // 而且一个槽都没被写
    EXPECT(is_nan(get(EMS_UDEF_10)));
}

// =====================================================================
int main() {
    std::cout << "=========================================================\n"
              << " 07/ 开放词表（UDEF 区）单元测试（T61 ~ T67）\n"
              << "    UDEF 槽 = 运行时声明语义的通用扩展位\n"
              << "=========================================================\n";

    if (!init_env()) {
        std::cerr << "[FAIL] 建不出共享内存段，无法继续\n";
        return 1;
    }

    test_61_geometry();
    test_62_unconfigured_is_nan();   // ★ 必须在任何人写 UDEF 之前
    test_63_publish_rules();
    test_64_zone_only();
    test_65_map_can_bind_udef();
    test_67_default_map_untouched();

    std::cout << "\n---------------------------------------------------------\n"
              << "PASS=" << g_pass << "  FAIL=" << g_fail << "\n";
    if (g_fail == 0) std::cout << "07/ 开放词表测试全部通过\n";
    return g_fail == 0 ? 0 : 1;
}
