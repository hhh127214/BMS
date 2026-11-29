// =====================================================================
// 13/ — 多设备接入参数集合（配置通道② 的「多台」形态）
//
// 定位：device_conn_conf.h 管**一台**怎么解析，本文件管**一组**怎么找齐。
//   单台的严格校验**只有一处实现**（复用 load_device_conn_path），本文件不
//   重写任何字段规则 —— 两份校验迟早会走样，而走样的表现是「界面说合法的
//   文件，端侧拒了」。
//
// 目录布局（D1，2026-11-21 定）：
//
//     config/point-map/
//         DEV-PCS-01.csv      ← 点表（既有的 pointmap.device_path()）
//         DEV-PCS-01.conn     ← 接入参数（本文件新增）
//         DEV-METER-01.csv
//         DEV-METER-01.conn
//         active.conn         ← 老的单台文件（只在「没有任何 <id>.conn」时兜底）
//
//   为什么 flat、不建 active.d/ 子目录：
//     一次装配 = 一份点表 + 一份接入参数（见 device_conn_conf.h 头部），
//     两者用**同一个 stem**放在同一目录，现场 ls 一眼就能看出哪台缺哪份；
//     另建子目录会多出一套目录约定，而目录约定只能有一处（EMS_POINT_MAP_DIR）。
//
// 三条纪律（与单台解析"不编默认值"一脉相承）：
//   ① 目录里**没有** <id>.conn 且没有 active.conn ⇒ kEmpty。这是"还没配"的
//      正常状态，不是错误 —— 调用方自己决定怎么提示，不许编一台出来。
//   ② 任一 <id>.conn 非法 ⇒ **整体** kInvalid，且报告里必须指名是哪个文件。
//      多台下"整体失败"比"跳过坏的那台"安全：跳过会让屏幕少一台设备，
//      而少的那台没有任何报错，是标准的静默失败。
//   ③ 文件名 stem 必须**逐字**等于文件内 device_id ⇒ 否则硬失败。
//      两个"这台是谁"的真相源（文件名 / 文件内容）只要分叉，日志、点表
//      文件名、界面台账就会指向不同的东西，且三者都不报错。
//
// ★ 本文件**不负责** socket、不负责轮询、不读点表 —— 它只回答"有哪几台、
//   各自的参数是什么"。采集进程拿到 items 之后怎么调度是它自己的事。
//
// 编译：纯头文件，C++17，标准库 + 平台目录 API（与 13/ 其余部分一致，
//       刻意不引 <filesystem>：老 MinGW 还要额外链 libstdc++fs）。
// =====================================================================

#pragma once

#include "device_conn_conf.h"   // DeviceConn / ConnLoad / load_device_conn_path

#include <algorithm>
#include <string>
#include <vector>

#ifdef _WIN32
#  include <windows.h>
#else
#  include <dirent.h>
#endif

namespace ems {
namespace modbus {

// 集合加载结果。三态**刻意分开**，理由同单台：给现场的处置建议完全不同
// （去界面配 / 去修某个文件 / 已经在跑）。
enum class ConnSetLoad {
    kOk,        // 读到了一台或多台
    kEmpty,     // 一份都没有 —— 正常状态，不是错误
    kInvalid,   // 有文件但不合法 —— 硬失败
};

inline const char* conn_set_load_name(ConnSetLoad s) {
    switch (s) {
    case ConnSetLoad::kOk:      return "已加载";
    case ConnSetLoad::kEmpty:   return "未配置";
    case ConnSetLoad::kInvalid: return "配置非法";
    }
    return "?";
}

struct DeviceConnSet {
    std::vector<DeviceConn> items;      // 按 device_id 字典序，顺序稳定可复现
    bool        from_legacy_single = false;  // true = 走的是老的 active.conn 兜底
    std::string dir;                    // 本次扫描的目录（报错时要能说清在哪找的）
    // 目录里被忽略的非 .conn 文件（Excel 临时文件、说明文档…）。
    // ★ 不静默：计数 + 留前几个名字，报告里写出来。忽略是合理的，
    //   "忽略但不告诉人"不是。
    int         ignored_files = 0;
    std::vector<std::string> ignored_names;
};

namespace conn_set_detail {

inline bool has_suffix(const std::string& s, const char* suf) {
    const std::string x(suf);
    return s.size() >= x.size() && s.compare(s.size() - x.size(), x.size(), x) == 0;
}

inline std::string stem_of(const std::string& name) {
    return name.substr(0, name.size() - 5);   // 去掉 ".conn"
}

// 列目录下的**普通文件**。成功返回 true（空目录也算成功，names 为空）。
// 目录不存在 / 打不开返回 false，并在 *err 里写原因 —— 调用方据此区分
// "没配" 与 "路径错了"，这两件事的处置完全不同。
inline bool list_files(const std::string& dir, std::vector<std::string>* names,
                       std::string* err) {
#ifdef _WIN32
    const DWORD attr = GetFileAttributesA(dir.c_str());
    if (attr == INVALID_FILE_ATTRIBUTES || !(attr & FILE_ATTRIBUTE_DIRECTORY)) {
        if (err) *err = "目录不存在：" + dir;
        return false;
    }
    // ★ 空目录时 FindFirstFile 返回 INVALID_HANDLE_VALUE 且 GetLastError()
    //   是 ERROR_FILE_NOT_FOUND —— 那是"目录在、里面没东西"，不是失败。
    const std::string pattern = dir + "\\*";
    WIN32_FIND_DATAA fd;
    HANDLE h = FindFirstFileA(pattern.c_str(), &fd);
    if (h == INVALID_HANDLE_VALUE) {
        if (GetLastError() == ERROR_FILE_NOT_FOUND) return true;
        if (err) *err = "目录打不开：" + dir;
        return false;
    }
    do {
        if (fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) continue;
        names->push_back(std::string(fd.cFileName));
    } while (FindNextFileA(h, &fd));
    FindClose(h);
    return true;
#else
    DIR* d = ::opendir(dir.c_str());
    if (d == nullptr) {
        if (err) *err = "目录不存在或不可读：" + dir;
        return false;
    }
    struct dirent* e = nullptr;
    while ((e = ::readdir(d)) != nullptr) {
        const std::string n(e->d_name);
        if (n == "." || n == "..") continue;
        // 只收普通文件：子目录不是一台设备，也不该被当成忽略项去报
        if (e->d_type != DT_REG && e->d_type != DT_UNKNOWN) continue;
        names->push_back(n);
    }
    ::closedir(d);
    return true;
#endif
}

// 老的单台文件兜底。<id>.conn 一个都没有时才走这条 —— 存量现场不受影响。
inline ConnSetLoad load_legacy(const std::string& dir, DeviceConnSet* set,
                               std::string* report) {
    DeviceConn one;
    std::string why;
    const ConnLoad r = load_device_conn_at(dir, &one, &why, nullptr);
    if (r == ConnLoad::kOk) {
        set->items.clear();
        set->items.push_back(one);
        set->from_legacy_single = true;
        if (report) {
            *report = "按老布局加载：只有一份 " + std::string(conn_file_name()) +
                      "（单台）。新增第二台时，请让平台写出 <设备号>.conn —— "
                      "多台之下这份文件会被忽略，不会与新格式混用。";
        }
        return ConnSetLoad::kOk;
    }
    if (r == ConnLoad::kMissing) {
        if (report) {
            *report = "没有接入参数：目录里既没有 <设备号>.conn，也没有老的 " +
                      std::string(conn_file_name()) + "（" + dir +
                      "）。这不是错误 —— 现场还没配。";
        }
        return ConnSetLoad::kEmpty;
    }
    // 老文件存在但非法：硬失败，不回落、不猜
    if (report) *report = std::string("老的 ") + conn_file_name() + " 不合法：" + why;
    return ConnSetLoad::kInvalid;
}

}  // namespace conn_set_detail

// =====================================================================
// 加载一组接入参数
//
// 判定顺序（顺序本身就是判据，改顺序 = 改语义）：
//   1. 目录里找 *.conn（排除老的 active.conn）
//   2. 有 → 逐个严格解析；任一非法即整体失败
//   3. 没有 → 回落老的 active.conn
//   4. 连老的也没有 → kEmpty
//
// 成功时 *out 被整体替换（不做增量合并：合并会让"上一轮的第 3 台"残留下来，
// 而已删掉的那台在屏幕上依然在 —— 那是本模块最想避免的一类假象）。
// 失败时 *out 不被改动，调用方不能假定里面有什么可用值。
// =====================================================================
inline ConnSetLoad load_device_conn_set_dir(const std::string& dir,
                                           DeviceConnSet* out,
                                           std::string* report) {
    DeviceConnSet set;
    set.dir = dir;

    std::vector<std::string> names;
    std::string err;
    const bool dir_ok = conn_set_detail::list_files(dir, &names, &err);

    // 目录都不在：只剩"老的单文件"这一种可能，直接走兜底
    if (!dir_ok) {
        const ConnSetLoad r = conn_set_detail::load_legacy(dir, &set, report);
        if (r == ConnSetLoad::kOk && out) *out = set;
        return r;
    }

    std::sort(names.begin(), names.end());   // 枚举顺序依文件系统而定，先归一

    std::vector<std::string> conns;
    for (const std::string& n : names) {
        if (n == conn_file_name()) continue;          // 老文件，单独兜底
        if (!conn_set_detail::has_suffix(n, ".conn")) {
            ++set.ignored_files;
            if (set.ignored_names.size() < 5) set.ignored_names.push_back(n);
            continue;
        }
        conns.push_back(n);
    }

    if (conns.empty()) {
        const ConnSetLoad r = conn_set_detail::load_legacy(dir, &set, report);
        if (r == ConnSetLoad::kOk && out) *out = set;
        return r;
    }

    for (const std::string& n : conns) {
        const std::string path = dir + "/" + n;
        DeviceConn c;
        std::string why;
        if (load_device_conn_path(path, &c, &why) != ConnLoad::kOk) {
            if (report) {
                *report = "接入参数不合法 → " + n + "：" + why +
                          "（该目录下所有设备的配置都未生效，请先修这一份）";
            }
            return ConnSetLoad::kInvalid;
        }
        // ③ 文件名 stem 必须逐字等于 device_id
        const std::string stem = conn_set_detail::stem_of(n);
        if (stem != c.device_id) {
            if (report) {
                *report = "文件名与设备号不一致 → " + n + "：文件里写的是 device_id=" +
                          c.device_id + "，文件名是 " + stem +
                          "。两者只要分叉，点表文件名、界面台账、日志就会指向不同的东西。";
            }
            return ConnSetLoad::kInvalid;
        }
        set.items.push_back(c);
    }

    // 稳定顺序：按 device_id 字典序（不按文件名，虽然此处两者相同 ——
    // 判据写在语义上，而不是依赖"两者恰好相同"这个巧合）
    std::sort(set.items.begin(), set.items.end(),
              [](const DeviceConn& a, const DeviceConn& b) {
                  return a.device_id < b.device_id;
              });

    // device_id 重复防护：Windows 上文件名不区分大小写建不出 A/a 两个文件，
    // 但 Linux 现场能。重复 = 同一台出现两次 = 两套参数，必须拒。
    for (std::size_t i = 1; i < set.items.size(); ++i) {
        if (set.items[i].device_id == set.items[i - 1].device_id) {
            if (report) {
                *report = "设备号重复：两台都叫 " + set.items[i].device_id +
                          "（文件名大小写不同也会落到这里）";
            }
            return ConnSetLoad::kInvalid;
        }
    }

    if (report) {
        *report = "已加载 " + std::to_string(set.items.size()) + " 台（" + dir + "）";
        if (set.ignored_files > 0) {
            *report += "；忽略 " + std::to_string(set.ignored_files) +
                       " 个非 .conn 文件（";
            for (std::size_t i = 0; i < set.ignored_names.size(); ++i) {
                if (i) *report += "、";
                *report += set.ignored_names[i];
            }
            if (static_cast<int>(set.ignored_names.size()) < set.ignored_files) {
                *report += "…";
            }
            *report += "）";
        }
    }
    if (out) *out = set;
    return ConnSetLoad::kOk;
}

// 按约定目录加载（config/point-map）
inline ConnSetLoad load_device_conn_set_default(DeviceConnSet* out,
                                               std::string* report) {
    return load_device_conn_set_dir(default_point_map_dir(), out, report);
}

// 打印用（probe 的 --dump-conn-set / 现场核对）
inline std::string format_device_conn_set(const DeviceConnSet& s) {
    std::string t = "共 " + std::to_string(s.items.size()) + " 台";
    if (s.from_legacy_single) t += "（老布局：单台 " + std::string(conn_file_name()) + "）";
    t += "\n";
    for (std::size_t i = 0; i < s.items.size(); ++i) {
        t += "  [" + std::to_string(i + 1) + "] " + format_device_conn(s.items[i]) + "\n";
    }
    return t;
}

}  // namespace modbus
}  // namespace ems
