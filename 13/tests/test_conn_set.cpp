// =====================================================================
// 13/ 单元测试 —— 多设备接入参数集合（C01~C08）
//
//   C01 目录不存在            → kEmpty（"还没配"，不是错误）
//   C02 空目录                → kEmpty
//   C03 只有老的 active.conn  → kOk + from_legacy_single（存量现场零变化）
//   C04 两个 <id>.conn        → 2 台，按 device_id 字典序（枚举顺序无关）
//   C05 文件名 ≠ device_id    → kInvalid，且报告指名文件
//   C06 一份坏文件            → 整体 kInvalid，报告指名该文件（不是别的）
//   C07 混入 note.txt         → 不拒，但报告里写明忽略了什么
//   C08 active.conn 与新格式并存 → 只用新格式，老文件被忽略
//
// 为什么单独一个 exe、而不是塞进 test_modbus_tcp.cpp：
//   那个文件是「协议层」（socket ↔ 字节），本文件是「配置契约」。
//   混在一起的话，"配置解析坏了"与"协议实现坏了"在日志上长得一模一样，
//   而这两类问题的处置完全不同（改文件 / 改代码）。
//
// 编译：13/scripts/build_test_connset.bat
// 运行：工作目录必须是 13\（临时目录建在 build\connset\ 下）
// =====================================================================

#include "device_conn_set.h"

#include <cstdio>
#include <iostream>
#include <string>

#ifdef _WIN32
#  include <direct.h>
#  define EMS_MKDIR(p) ::_mkdir(p)
#else
#  include <sys/stat.h>
#  define EMS_MKDIR(p) ::mkdir((p), 0755)
#endif

using namespace ems;
using namespace ems::modbus;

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

// 报告里"包含某段文字"是这批测试的主要判据：错误信息能不能让现场看懂，
// 和"没报错"一样重要。
static bool has(const std::string& s, const char* needle) {
    return s.find(needle) != std::string::npos;
}

static const char* kBase = "build\\connset";

static void mkdirs(const std::string& path) {
    // 逐级建：build → build\connset → build\connset\xxx
    std::string acc;
    for (std::size_t i = 0; i <= path.size(); ++i) {
        if (i == path.size() || path[i] == '\\' || path[i] == '/') {
            if (!acc.empty()) EMS_MKDIR(acc.c_str());   // 已存在时返回 -1，忽略
        }
        if (i < path.size()) acc += path[i];
    }
}

static bool write_file(const std::string& path, const std::string& text) {
    std::FILE* f = std::fopen(path.c_str(), "wb");
    if (!f) return false;
    std::fwrite(text.data(), 1, text.size(), f);
    std::fclose(f);
    return true;
}

// 一份**合法**的接入参数。字段顺序与 14/connconf.py 的 KEYS 一致。
static std::string conn_text(const std::string& device_id,
                             const char* host = "192.168.1.10",
                             int unit = 3) {
    std::string t;
    t += "format=ems-device-conn/1\n";
    t += "device_id=" + device_id + "\n";
    t += "protocol=modbus_tcp\n";
    t += "source_kind=real\n";
    t += "host=" + std::string(host) + "\n";
    t += "port=502\n";
    t += "unit_id=" + std::to_string(unit) + "\n";
    t += "sim_host=127.0.0.1\n";
    t += "sim_port=1502\n";
    t += "poll_period_ms=100\n";
    t += "timeout_ms=1000\n";
    t += "auto_reconnect=1\n";
    t += "enabled=1\n";
    return t;
}

// ---------------------------------------------------------------------

static void c01_missing_dir() {
    std::printf("[C01] 目录不存在 → kEmpty（不是错误）\n");
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir("build\\connset\\no_such_dir", &s, &rep);
    EXPECT(r == ConnSetLoad::kEmpty);
    EXPECT(s.items.empty());
    EXPECT(has(rep, "不是错误"));
}

static void c02_empty_dir() {
    std::printf("[C02] 空目录 → kEmpty\n");
    const std::string d = std::string(kBase) + "\\c02";
    mkdirs(d);
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir(d, &s, &rep);
    EXPECT(r == ConnSetLoad::kEmpty);
    EXPECT(s.items.empty());
    EXPECT(s.ignored_files == 0);
}

static void c03_legacy_single() {
    std::printf("[C03] 只有 active.conn → 回落单台，标记 from_legacy_single\n");
    const std::string d = std::string(kBase) + "\\c03";
    mkdirs(d);
    write_file(d + "\\active.conn", conn_text("DEV-OLD", "10.0.0.5", 1));
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir(d, &s, &rep);
    EXPECT(r == ConnSetLoad::kOk);
    EXPECT(s.from_legacy_single);
    EXPECT(s.items.size() == 1);
    if (s.items.size() == 1) {
        EXPECT(s.items[0].device_id == "DEV-OLD");
        EXPECT(s.items[0].host == "10.0.0.5");
        EXPECT(s.items[0].unit_id == 1);
        EXPECT(conn_is_sim(s.items[0]) == false);     // 顺带确认形态判定没被改写
    }
    EXPECT(has(rep, "老布局"));
}

static void c04_two_devices_sorted() {
    std::printf("[C04] 两个 <id>.conn → 2 台，按 device_id 字典序\n");
    const std::string d = std::string(kBase) + "\\c04";
    mkdirs(d);
    // 故意先造 DEV-Z 再造 DEV-A：目录枚举顺序在 NTFS/Linux 上不同，
    // 断言按 device_id 排序，才能两边都稳定。
    write_file(d + "\\DEV-Z.conn", conn_text("DEV-Z", "10.0.0.9", 9));
    write_file(d + "\\DEV-A.conn", conn_text("DEV-A", "10.0.0.1", 2));
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir(d, &s, &rep);
    EXPECT(r == ConnSetLoad::kOk);
    EXPECT(!s.from_legacy_single);
    EXPECT(s.items.size() == 2);
    if (s.items.size() == 2) {
        EXPECT(s.items[0].device_id == "DEV-A");
        EXPECT(s.items[1].device_id == "DEV-Z");
        EXPECT(s.items[0].unit_id == 2);
        EXPECT(s.items[1].unit_id == 9);
    }
    EXPECT(has(format_device_conn_set(s), "共 2 台"));
}

static void c05_stem_mismatch() {
    std::printf("[C05] 文件名 ≠ device_id → kInvalid 且指名文件\n");
    const std::string d = std::string(kBase) + "\\c05";
    mkdirs(d);
    write_file(d + "\\DEV-X.conn", conn_text("DEV-Y", "10.0.0.1", 1));
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir(d, &s, &rep);
    EXPECT(r == ConnSetLoad::kInvalid);
    EXPECT(has(rep, "DEV-X.conn"));      // 说的是文件名
    EXPECT(has(rep, "DEV-Y"));           // 也说出文件里到底写的谁
    EXPECT(s.items.empty());             // 失败时 out 不被改动
}

static void c06_one_bad_file_rejects_all() {
    std::printf("[C06] 一份坏文件 → 整体 kInvalid，报告指名该文件\n");
    const std::string d = std::string(kBase) + "\\c06";
    mkdirs(d);
    write_file(d + "\\DEV-GOOD.conn", conn_text("DEV-GOOD", "10.0.0.1", 1));
    // 未知键 hots= （拼错 host）：单台解析的纪律是硬失败
    write_file(d + "\\DEV-BAD.conn",
               "format=ems-device-conn/1\n"
               "device_id=DEV-BAD\n"
               "protocol=modbus_tcp\n"
               "hots=10.0.0.2\n"
               "port=502\n"
               "unit_id=2\n"
               "poll_period_ms=100\n"
               "timeout_ms=1000\n"
               "auto_reconnect=1\n"
               "enabled=1\n");
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir(d, &s, &rep);
    EXPECT(r == ConnSetLoad::kInvalid);
    EXPECT(has(rep, "DEV-BAD.conn"));     // 指名的必须是坏的那一份
    EXPECT(!has(rep, "DEV-GOOD.conn"));   // 不能冤枉好的那一份
    EXPECT(s.items.empty());
}

static void c07_ignored_files_reported() {
    std::printf("[C07] 混入非 .conn 文件 → 不拒，但报告写明忽略了什么\n");
    const std::string d = std::string(kBase) + "\\c07";
    mkdirs(d);
    write_file(d + "\\DEV-A.conn", conn_text("DEV-A", "10.0.0.1", 1));
    write_file(d + "\\note.txt", "device list\n");
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir(d, &s, &rep);
    EXPECT(r == ConnSetLoad::kOk);
    EXPECT(s.items.size() == 1);
    EXPECT(s.ignored_files == 1);
    EXPECT(has(rep, "note.txt"));
    EXPECT(has(rep, "忽略"));
}

static void c08_new_format_wins_over_legacy() {
    std::printf("[C08] active.conn 与新格式并存 → 只用新格式\n");
    const std::string d = std::string(kBase) + "\\c08";
    mkdirs(d);
    write_file(d + "\\active.conn", conn_text("DEV-OLD", "10.0.0.5", 5));
    write_file(d + "\\DEV-A.conn", conn_text("DEV-A", "10.0.0.1", 1));
    DeviceConnSet s;
    std::string rep;
    const ConnSetLoad r = load_device_conn_set_dir(d, &s, &rep);
    EXPECT(r == ConnSetLoad::kOk);
    EXPECT(!s.from_legacy_single);
    EXPECT(s.items.size() == 1);
    if (s.items.size() == 1) EXPECT(s.items[0].device_id == "DEV-A");
    // active.conn 被当作老文件排除，不该被算进"忽略的非 .conn 文件"
    EXPECT(s.ignored_files == 0);
}

int main() {
    // ★ 与 test_modbus_tcp.cpp 同一条理由：stdout 重定向到文件后是全缓冲，
    //   末尾 flush 一丢，PASS= 会跟着整份消失而退出码仍为 0。
    std::setvbuf(stdout, nullptr, _IONBF, 0);

    std::printf("=== 13/ 多设备接入参数集合 单元测试 ===\n\n");

    mkdirs(std::string(kBase));

    c01_missing_dir();
    c02_empty_dir();
    c03_legacy_single();
    c04_two_devices_sorted();
    c05_stem_mismatch();
    c06_one_bad_file_rejects_all();
    c07_ignored_files_reported();
    c08_new_format_wins_over_legacy();

    std::printf("\n");
    if (g_fail == 0) std::printf("ALL TESTS PASSED\n");
    std::printf("PASS=%d FAIL=%d\n", g_pass, g_fail);
    return g_fail == 0 ? 0 : 1;
}
