#!/bin/sh
# =====================================================================
# 11/ build_linux.sh — 板上（Linux/ARM64，aarch64 gcc）编译联调进程
#
# 与 11/scripts/build.bat 等价，但：
#   · 去掉 -lws2_32（BSD socket 在 libc，Linux 不需要）
#   · 增加 -I ../13/src（ModbusDeviceIO 真实模式需要）
#   · 默认 -O2；若想抓警告可临时改 -Wall -Wextra
#
# Linux 编译修正（原生 gcc 才暴露，Windows/MinGW 被别的头间接带过）：
#   · 用 gnu11/gnu++17 而非 c11/c++17 —— 后者关掉 _DEFAULT_SOURCE，
#     导致 clock_gettime / CLOCK_REALTIME 不可见
#   · -include sys/ipc.h  → 提供 key_t（rt_db_private.h 的 Linux 分支
#     误写 <sys/types.h>，而 key_t 实际定义在 <sys/ipc.h>；且 rt_db_api.c
#     的 include 顺序是先 include rt_db_private.h 后 include sys/ipc.h，
#     单靠源文件 include 无法在声明点拿到 key_t）
#   · -include time.h    → 提供 struct timespec / clock_gettime 声明
#      （rt_db_api.c 本身漏了 #include <time.h>）
# 上述修正只作用于本脚本，不碰 07/vendor 头文件，Windows 构建不受影响。
#
# 用法（板端）：
#   cd /opt/ems/BMS/11
#   sh scripts/build_linux.sh
# 产物：build/rtdb_initializer  build/device_side  build/ems_side  build/ems_record
#   ems_record = C3：只读 RT_DB 导出实录 CSV（供 14/ LiveEngine 尾随入库）
# =====================================================================
set -e

cd "$(dirname "$0")/.."
mkdir -p build

CFLAGS="-std=gnu11 -O2 -include sys/ipc.h -include time.h"
CXXFLAGS="-std=gnu++17 -O2 -include sys/ipc.h -include time.h"

RTDB_INC="-I ../07/src/rtdb -I ../07/vendor/rt_db"
INC="-I src -I ../04/src -I ../05/src -I ../06/src -I ../07/src \
-I ../08/src -I ../P2/src -I ../07/src/rtdb -I ../07/vendor/rt_db -I ../13/src"

echo "=== [1/5] RT_DB C 库 ==="
gcc $CFLAGS $RTDB_INC -c ../07/vendor/rt_db/rt_db_api.c   -o build/rt_db_api.o
gcc $CFLAGS $RTDB_INC -c ../07/src/rtdb/ems_point_table.c  -o build/ems_point_table.o
gcc $CFLAGS $RTDB_INC -c ../07/src/rtdb/ems_rt_db_setup.c  -o build/ems_rt_db_setup.o

RTDBOBJS="build/rt_db_api.o build/ems_point_table.o build/ems_rt_db_setup.o"

echo "=== [2/5] rtdb_initializer ==="
g++ $CXXFLAGS -I src -I ../07/src/rtdb -I ../07/vendor/rt_db \
    src/main_initializer.cpp $RTDBOBJS -o build/rtdb_initializer -pthread

echo "=== [3/5] device_side（含 Modbus 真实模式）==="
g++ $CXXFLAGS $INC \
    src/main_device.cpp $RTDBOBJS -o build/device_side -pthread

echo "=== [4/5] ems_side ==="
g++ $CXXFLAGS $INC \
    src/main_ems.cpp $RTDBOBJS -o build/ems_side -pthread

echo "=== [5/5] ems_record（C3：RT_DB -> 实录 CSV 导出器，供 LiveEngine 尾随入库）==="
g++ $CXXFLAGS $INC \
    src/main_record.cpp $RTDBOBJS -o build/ems_record -pthread

echo "=== BUILD OK ==="
ls -l build/rtdb_initializer build/device_side build/ems_side build/ems_record
