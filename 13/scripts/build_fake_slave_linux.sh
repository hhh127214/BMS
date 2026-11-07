#!/bin/sh
# =====================================================================
# 13/ build_fake_slave_linux.sh — 板上编译 Modbus TCP 假从站（离线自测桩）
#
# fake_slave 是 Modbus TCP **服务端**，模拟一台真实 PCS/BMS/电表：
#   · --follow  把收到的指令(CMD.P_BAT)回灌成量测(MEAS.P_BAT)，模拟会动的设备
#   · 寄存器初值走 fill_nominal()（与 13/tests 同一口径），与默认点表映射对齐
#
# 仅用于离线自测（A 层验证），**不进生产部署**。
#
# 用法（板端）：
#   cd /opt/ems/BMS/13
#   sh scripts/build_fake_slave_linux.sh
# 产物：build/fake_slave
# =====================================================================
set -e

cd "$(dirname "$0")/.."
mkdir -p build

g++ -std=c++17 -O2 -I src -I ../07/src/rtdb \
    src/fake_slave_main.cpp -o build/fake_slave -pthread

echo "=== BUILD OK: build/fake_slave ==="
echo "   运行：./build/fake_slave --port 15020 --follow &"
