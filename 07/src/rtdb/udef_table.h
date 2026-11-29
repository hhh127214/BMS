// =====================================================================
// 07/rtdb — UDEF 开放扩展槽的**语义表**（v1.13）
//
// 解决什么问题
// ------------
// `ems_point_table.h` 里的 UDEF 区是 32 个**通用槽位**（UDEF.01..UDEF.32）。
// 之所以是通用槽而不是"绝缘电阻 / 簇电压 / 风扇…"这样的实名点，是因为
// 点名是编译期枚举 —— 每加一个量都要重编译四个 exe。开放词表的做法是：
// 槽位固定、**语义外置**。这张表就是"外置的那一半"。
//
//   UDEF.07 是什么？    → 这张表说它是"直流侧绝缘电阻 / MΩ / IOA 4020"
//   没人声明怎么办？    → 值保持 NaN，且本模块在启动时 WARN 出来
//
// 文件格式（config/point-map/udef.csv，UTF-8，逗号分隔）
// ------------------------------------------------------
//   # 注释行、空行跳过；首行可为表头（首列小写 == "slot"）
//   slot,label,unit,ioa,scale,note
//     1  .. 32     槽位号（对应 UDEF.01..UDEF.32）
//     label        中文名（给人看：日志、界面）
//     unit         单位（可空）
//     ioa          IEC104 上送的 IOA；**0 或空 = 不上送**（默认）
//     scale        工程量 × scale = 协议值（空 = 1）
//     note         备注（可含逗号，取最后一段）
//
// 为什么 ioa 默认 0（不上送）
// --------------------------
//   上送点一变，调度侧的转发表就得跟着改 —— 那是跨单位的协调动作，不能
//   由"我们加了几个诊断量"单方面决定。所以默认只进实时库与界面，
//   要上送时在配置里显式填 IOA。这与 A1 的纪律同源：
//   **默认落在"不改变对外契约"的那一侧**。
//
// 为什么这个文件缺失不报错
// ------------------------
//   没有 UDEF 行的设备表是绝大多数（默认 32 点表就一条都没有）。文件缺失
//   等于"这个站没有自定义点"，是正常状态；报错会让每次启动都带一条红字，
//   久了就没人看了。真正要提示的是**不一致**：
//   设备表绑了 UDEF.07，但这里没声明它是什么 —— 那才是排障时要命的情况。
// =====================================================================

#pragma once

#include <cctype>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

namespace ems {
namespace udef {

// 槽位总数，必须与 ems_point_table.h 的 EMS_UDEF_END - EMS_UDEF_BEGIN 一致。
// 不直接抄那个宏是因为本头文件要能被不含点表的工具单独 include；
// 一致性由 07/tests/test_udef_slots.cpp 的 T61 钉住。
constexpr int kSlots = 32;

struct Entry {
    int         slot  = 0;      // 1..32
    std::string label;          // 中文名
    std::string unit;           // 单位（可空）
    int         ioa   = 0;      // 0 = 不上送
    double      scale = 1.0;    // 工程量 × scale = 协议值
    std::string note;
};

struct Table {
    Entry       e[kSlots];
    std::size_t n = 0;

    bool empty() const { return n == 0; }

    // 按槽号（1..32）查
    const Entry* find(int slot) const {
        for (std::size_t i = 0; i < n; ++i) {
            if (e[i].slot == slot) return &e[i];
        }
        return nullptr;
    }
    // 按站级索引查（调用方传 EMS_UDEF_BEGIN 起的索引）
    const Entry* find_by_slot_index(int slot) const { return find(slot); }
};

// ---------------------------------------------------------------------
// 路径由调用方给（不在这里算）
//
// 为什么不自己找 exe 目录：那要 windows.h / MAX_PATH，而"点表目录"这件事
// 13/src/modbus_point_map.h 的 default_point_map_dir() 已经解决过一次 ——
// 两个地方各算一次，迟早会算出两个不同的目录，而这种错在日志里看起来
// 完全正常（"文件没找到，按没有自定义点跑"）。
// 现场用法：udef.csv 与 active.csv 放同一个目录。
// ---------------------------------------------------------------------

// ---------------------------------------------------------------------
// 解析
//
// 返回三类结果（调用方需要区分，因为处置完全不同）：
//   kOk        加载成功（n 可能是 0 —— 空表是合法的）
//   kMissing   文件不存在（正常状态，不算错）
//   kBad       文件存在但格式错（要报，因为"配置写错了却按没配跑"最危险）
// ---------------------------------------------------------------------
enum class LoadResult { kOk, kMissing, kBad };

inline std::string trim(const std::string& s) {
    std::size_t a = 0, b = s.size();
    while (a < b && (s[a] == ' ' || s[a] == '\t' || s[a] == '\r' || s[a] == '\n')) ++a;
    while (b > a && (s[b - 1] == ' ' || s[b - 1] == '\t' ||
                     s[b - 1] == '\r' || s[b - 1] == '\n')) --b;
    return s.substr(a, b - a);
}

inline LoadResult load(const char* path, Table* out, std::string* report) {
    auto fail = [&](const std::string& s) {
        if (report) *report = s;
        return LoadResult::kBad;
    };
    if (out == nullptr) return fail("内部错误：out 为空");
    *out = Table{};
    if (report) report->clear();

    std::FILE* f = std::fopen(path, "rb");
    if (f == nullptr) {
        if (report) *report = std::string("没有自定义槽位（未找到 ") + path + "）";
        return LoadResult::kMissing;
    }

    char        buf[1024];
    int         lineNo = 0;
    bool        headerSeen = false;
    bool        first = true;

    while (std::fgets(buf, sizeof(buf), f) != nullptr) {
        ++lineNo;
        std::string line(buf);
        // 去 UTF-8 BOM（Excel 另存 CSV 会带）
        if (first && line.size() >= 3 &&
            static_cast<unsigned char>(line[0]) == 0xEF &&
            static_cast<unsigned char>(line[1]) == 0xBB &&
            static_cast<unsigned char>(line[2]) == 0xBF) {
            line.erase(0, 3);
        }
        first = false;

        const std::string t = trim(line);
        if (t.empty() || t[0] == '#') continue;

        if (!headerSeen) {
            headerSeen = true;
            const std::size_t c = t.find(',');
            std::string h = (c == std::string::npos) ? t : t.substr(0, c);
            h = trim(h);
            for (std::size_t i = 0; i < h.size(); ++i) {
                h[i] = static_cast<char>(std::tolower(static_cast<unsigned char>(h[i])));
            }
            if (h == "slot") continue;      // 表头行
        }

        // 拆 6 列：前 5 个逗号切字段，第 6 段（note）可含逗号
        std::string col[6];
        int nf = 0, splits = 0;
        std::string cur;
        for (char ch : line) {
            if (ch == ',' && splits < 5) {
                col[nf++] = trim(cur);
                cur.clear();
                ++splits;
            } else if (ch != '\r' && ch != '\n') {
                cur += ch;
            }
        }
        col[nf++] = trim(cur);

        if (nf < 2) {
            std::fclose(f);
            return fail("第 " + std::to_string(lineNo) +
                        " 行字段数不对（至少要有 slot,label 两列）");
        }
        if (out->n >= static_cast<std::size_t>(kSlots)) {
            std::fclose(f);
            return fail("第 " + std::to_string(lineNo) + " 行：超过 " +
                        std::to_string(kSlots) + " 个槽位");
        }

        // slot
        char* end = nullptr;
        const long slot = std::strtol(col[0].c_str(), &end, 10);
        if (end == col[0].c_str() || (end != nullptr && *end != '\0') ||
            slot < 1 || slot > kSlots) {
            std::fclose(f);
            return fail("第 " + std::to_string(lineNo) + " 行：slot 应为 1.." +
                        std::to_string(kSlots) + "，实际是 '" + col[0] + "'");
        }
        for (std::size_t i = 0; i < out->n; ++i) {
            if (out->e[i].slot == static_cast<int>(slot)) {
                std::fclose(f);
                return fail("第 " + std::to_string(lineNo) + " 行：槽位 " +
                            std::to_string(slot) + " 重复声明");
            }
        }

        Entry e;
        e.slot  = static_cast<int>(slot);
        e.label = col[1];
        e.unit  = (nf > 2) ? col[2] : std::string();

        // ioa：空 / 0 = 不上送
        e.ioa = 0;
        if (nf > 3 && !col[3].empty()) {
            char* pe = nullptr;
            const long v = std::strtol(col[3].c_str(), &pe, 10);
            if (pe == col[3].c_str() || (pe != nullptr && *pe != '\0') || v < 0) {
                std::fclose(f);
                return fail("第 " + std::to_string(lineNo) +
                            " 行：ioa 应为非负整数或留空，实际是 '" + col[3] + "'");
            }
            e.ioa = static_cast<int>(v);
        }

        // scale：空 = 1
        e.scale = 1.0;
        if (nf > 4 && !col[4].empty()) {
            char* pe = nullptr;
            const double v = std::strtod(col[4].c_str(), &pe);
            if (pe == col[4].c_str() || (pe != nullptr && *pe != '\0') || v == 0.0) {
                std::fclose(f);
                return fail("第 " + std::to_string(lineNo) +
                            " 行：scale 应为非零数值或留空，实际是 '" + col[4] + "'");
            }
            e.scale = v;
        }

        e.note = (nf > 5) ? col[5] : std::string();
        out->e[out->n++] = std::move(e);
    }
    std::fclose(f);
    return LoadResult::kOk;
}

}  // namespace udef
}  // namespace ems
