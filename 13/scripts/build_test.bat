@echo off
REM =====================================================================
REM  13\ build_test: Modbus 单元测试 T01~T15 / C01~C08 / T21~T30 / T40~T47
REM
REM  四层，职责不重叠（这是本模块测试结构的核心设计）： 
REM
REM    test_modbus_tcp.exe        协议层（T01~T15） 
REM        socket ↔ 字节。内置 fake 从站（13/src/fake_modbus_slave.h），
REM        **不需要 Python**，且能人为造出半包/串包/异常码/ByteCount 不符。 
REM        → 保证"我们的客户端符合协议，且异常路径处理正确"。 
REM
REM    test_conn_set.exe          接入参数集合（C01~C08） 
REM        一组 <设备号>.conn 怎么找齐 / 怎么拒。只有文件与目录，无 socket。 
REM        → 保证"配错一份文件"是硬失败且指名是哪一份，而不是少一台设备。 
REM
REM    test_modbus_device_io.exe  适配器契约（T21~T30） 
REM        32 点快照 / 分块读契约 / 指令原子性 / 部分成功 / 安全位。 
REM        同样只用 fake 从站，**不需要 Python**。 
REM
REM    test_modbus_bridge.exe     跨语言联调（T40~T47） 
REM        C++ 主站 ↔ **Python pymodbus** 从站。需要外部 Python + pymodbus， 
REM        所以单独一层、且**环境缺失时 SKIP 而非 FAIL**。 
REM        → 保证"两个独立实现之间能真正互通"。 
REM
REM  ★ 为什么必须分层：自己写两端等于自己和自己对答案。 
REM    协议层与契约层用的 fake 从站也是我们写的，双方共同误解协议时
REM    谁都发现不了（比如都把 32 位字序记成 AB）。只有拿别人的实现 
REM    （pymodbus）当对端，"我们的客户端符合协议"才第一次有外部证据。 
REM
REM  环境变量 EMS_PYTHON：指向装了 pymodbus 的 python.exe。 
REM    定位顺序：EMS_PYTHON → 本目录下 .venv\Scripts\python.exe → PATH 上的 python。 
REM    全都不可用时，bridge 层打印 SKIPPED=7 并以 0 退出（**skip 而非 fail**）。 
REM    建环境：python -m venv .venv
REM            .venv\Scripts\pip install -r sim\requirements.txt
REM
REM  ★ 全量基线因此有**两个合法值**（必须按本次实际跑到的那个上报）： 
REM      有 pymodbus → 13\ 贡献 874 (618 + 40 + 133 + 83) 
REM      无 pymodbus → 13\ 贡献 791 (跨语言层 7 条 SKIP) 
REM    （数字以 `python scripts\baseline.py` 实测为准；本机实测 = 16178，pymodbus 可用。）
REM    判据：本脚本末尾那行回显的**层数**，或 build\bridge_status.txt 里的 SKIPPED=。 
REM    ★ 为什么非要把这件事喊出来：SKIP 本身是有意的（环境问题不是代码缺陷）， 
REM      但如果构建脚本仍然印「三层测试全部通过」，那么「静默跳过」与「真的跑过」 
REM      在最终输出上**依然不可区分** —— 这正是本项目最忌讳的一类失败。 
REM =====================================================================

setlocal enabledelayedexpansion
cd /d "%~dp0\.."

if not exist build mkdir build

REM  ---------- python 解释器定位 ----------
REM  与 C++ 侧 which_python() 同一套顺序：显式变量优先，其次本地 venv。 
REM  为什么加 .venv 这一级：现场/CI 常常忘了设 EMS_PYTHON， 
REM  于是跨语言层整体 SKIP —— 看起来"跑过了"，实际这一层根本没验。 
REM  自动捡起 .venv 能让"照文档建了环境"的人默认就跑到这一层。 
REM
REM  ★ 这里必须用延迟展开 !CD! / !EMS_PYTHON!，**不能**用 %CD% —— 
REM    本仓库的实际路径可能含括号（例如 D:\wb(cn)\BMS\13）。cmd 在 
REM    解析 "if (...)" 块时，会把 %CD% 展开结果里的 ( ) 当成子表达式
REM    括号，块结构当场错乱，整个脚本在**执行任何一行之前**就报 
REM    「此时不应有 \BMS\13\.venv\Scripts\python.exe。」并以 255 退出。 
REM    延迟展开发生在解析之后，展开结果不再参与语法分析，故安全。 
if "!EMS_PYTHON!"=="" (
    if exist ".venv\Scripts\python.exe" (
        set "EMS_PYTHON=!CD!\.venv\Scripts\python.exe"
        echo [info] EMS_PYTHON 未设置，自动采用 .venv\Scripts\python.exe
    )
)

REM  ---------- 先确保 ems_point_table.o 存在 ----------
REM  ★ 无条件重编，**不要**改成 `if not exist`： 
REM    点表扩容（32 -> 40 点）时头文件变了而 .o 不重编，会出现 
REM    「同名点表两套内容」—— 编译期不报错，运行期按名字/索引取点错位。 
gcc -std=c11 -O2 -I ..\07\src\rtdb -I ..\07\vendor\rt_db ^
    -c ..\07\src\rtdb\ems_point_table.c -o build\ems_point_table.o
if errorlevel 1 ( echo [FAIL] ems_point_table.c & exit /b 1 )

set INC=-I src -I ..\07\src\rtdb -I ..\04\src
set LNK=build\ems_point_table.o -lws2_32

set FAIL=0

REM ---------- [0/5] 独立进程假从站（C1 控闭环实测的**基础设施**） ----------
REM  为什么必须在这里编：13\scripts\control_loop_test.py 要用 build\fake_slave.exe
REM  起一个**独立进程**的从站。若只在某人本机手工编过、不进构建脚本，
REM  换台机器（干净 clone / CI）就表现为"找不到 exe"，而脚本只在缺文件时 
REM  报一句 —— 这是**静默失败**：看起来是环境没准备好，实际是构建漏了东西。 
REM  编不出来就让本步直接 FAIL，而不是留个缺口。 
REM
REM  ★ 它**不是**测试、不产生断言计数，所以不影响 13\ 的基线（735 / 813）。 
echo === [0/5] fake_slave.exe (独立进程从站, 供 control_loop_test.py 用) ===
g++ -std=c++17 -Wall -O2 %INC% ^
    src\fake_slave_main.cpp %LNK% -o build\fake_slave.exe
if errorlevel 1 ( echo [FAIL] fake_slave compile error & exit /b 1 )
echo     built build\fake_slave.exe

REM ---------- [1/5] 协议层 ----------
echo === [1/5] test_modbus_tcp.exe (T01~T15 协议层) ===
g++ -std=c++17 -Wall -O2 %INC% ^
    tests\test_modbus_tcp.cpp %LNK% -o build\test_modbus_tcp.exe
if errorlevel 1 ( echo [FAIL] test_modbus_tcp compile error & exit /b 1 )
REM  ★ 输出**先落文件再 type**，而且必须查汇总行 —— 理由见文件尾 :check_summary。 
build\test_modbus_tcp.exe > build\layer1.log 2>&1
set L1_RC=%ERRORLEVEL%
type build\layer1.log
if not "%L1_RC%"=="0" ( echo [FAIL] test_modbus_tcp tests did not pass & set "FAIL=1" )
call :check_summary build\layer1.log test_modbus_tcp

REM ---------- [2/5] 接入参数集合契约 ----------
REM  为什么单独一层：它验的是「一组设备的配置怎么找齐」，既不是协议、 
REM  也不是点表快照。混进前两层的话，"配置文件坏了"与"代码坏了"在日志上
REM  长得一模一样，而这两类问题的处置完全不同（改文件 / 改代码）。 
echo.
echo === [2/5] test_conn_set.exe (C01~C08 多设备接入参数) ===
g++ -std=c++17 -Wall -O2 %INC% ^
    tests\test_conn_set.cpp -o build\test_conn_set.exe
if errorlevel 1 ( echo [FAIL] test_conn_set compile error & exit /b 1 )
build\test_conn_set.exe > build\layer_connset.log 2>&1
set LCS_RC=%ERRORLEVEL%
type build\layer_connset.log
if not "!LCS_RC!"=="0" ( echo [FAIL] test_conn_set tests did not pass & set "FAIL=1" )
call :check_summary build\layer_connset.log test_conn_set


REM ---------- [3/5] 适配器契约 ----------
echo.
echo === [3/5] test_modbus_device_io.exe (T21~T30 适配器契约) ===
g++ -std=c++17 -Wall -O2 %INC% ^
    tests\test_modbus_device_io.cpp %LNK% -o build\test_modbus_device_io.exe
if errorlevel 1 ( echo [FAIL] test_modbus_device_io compile error & exit /b 1 )
build\test_modbus_device_io.exe > build\layer2.log 2>&1
set L2_RC=%ERRORLEVEL%
type build\layer2.log
if not "%L2_RC%"=="0" ( echo [FAIL] test_modbus_device_io tests did not pass & set "FAIL=1" )
call :check_summary build\layer2.log test_modbus_device_io

REM ---------- [4/5] 跨语言联调 ----------
REM  ★ 环境缺失时本层会打印 SKIPPED=N 并以 0 退出 —— 那是**有意的**： 
REM    环境问题不是代码缺陷。但 SKIP 必须显式出现， 
REM    否则"静默跳过"与"真的跑过"在输出上不可区分。 
echo.
echo === [4/5] test_modbus_bridge.exe (T40~T47 跨语言联调) ===
if "!EMS_PYTHON!"=="" (
    echo     EMS_PYTHON 未设置，将尝试 PATH 上的 python
)
g++ -std=c++17 -Wall -O2 %INC% ^
    tests\test_modbus_bridge.cpp %LNK% -o build\test_modbus_bridge.exe
if errorlevel 1 ( echo [FAIL] test_modbus_bridge compile error & exit /b 1 )
REM  先删旧状态文件：否则上一轮留下的 SKIPPED=0 会让本轮被误判成"跑过了"。 
del /q build\bridge_status.txt 2>nul
build\test_modbus_bridge.exe
set BRIDGE_RC=%ERRORLEVEL%
if not "%BRIDGE_RC%"=="0" ( echo [FAIL] test_modbus_bridge tests did not pass & set "FAIL=1" )

REM  ---------- 判定第三层是否真的跑了 ----------
REM  读 exe 落的纯 ASCII 状态行（不是去 grep 中文输出，避免编码问题）。 
REM  文件不存在（exe 崩了/没落盘）→ 同样按「未跑」处理，**宁可多报 SKIP 不可漏报**。 
set BRIDGE_SKIPPED=1
findstr /C:"SKIPPED=0" build\bridge_status.txt >nul 2>nul
if not errorlevel 1 set BRIDGE_SKIPPED=0

REM ---------- [5/5] 收尾 ----------
echo.
if "%FAIL%"=="1" (
    echo [FAIL] 13\ Modbus 测试有失败项
    endlocal & exit /b 1
)
if "%BRIDGE_SKIPPED%"=="1" (
    echo [SKIP] 13\ Modbus 前三层通过：618 + 40 + 133；**跨语言层未运行** —— 缺 pymodbus
    echo        这不是代码缺陷，但本次 13\ 只贡献 791 条：全量以 scripts\baseline.py 实测为准。 
    echo        要补上第三层（83 条）： 
    echo            python -m venv .venv
    echo            .venv\Scripts\pip install -r sim\requirements.txt
    echo            set EMS_PYTHON=%%CD%%\.venv\Scripts\python.exe
    endlocal & exit /b 0
)
echo [OK] 13\ Modbus 四层测试全部通过 (874 条：618 + 40 + 133 + 83) 
endlocal & exit /b 0

REM =====================================================================
REM  :check_summary <logfile> <name>
REM
REM  断言汇总行（PASS=n）必须存在 —— 否则按「未通过」处理，而不是静默计 0。 
REM
REM  ★ 为什么必须要有这道闸：这两个 exe 用 std::printf 往 stdout 写，而 stdout
REM    **一旦重定向到文件就是全缓冲的**（默认 4 KB）。实测协议层那份输出总共
REM    只有 2408 字节，一个缓冲区装得下 —— 于是**整份输出都要等进程退出时那 
REM    一次 flush 才落盘**。只要那次 flush 没发生（异常终止 / 被外部结束）， 
REM    整份输出连同 `PASS=597` 一起消失，**而退出码仍然是 0**。 
REM    实测：连续 20 次里有 1 次输出 0 字节（也出现过 3149 / 3656 这种只丢一截的）。 
REM
REM    危害在于它是**静默**的：构建日志里的表现只是"这一步一条断言都没有"， 
REM    而 scripts/baseline.py 对 13\ 正是按「各 exe 汇总行相加」取值的 —— 
REM    于是全量基线凭空少 597，从日志上完全看不出少了什么。 
REM
REM    两道防线： 
REM      ① exe 里 setvbuf(stdout, nullptr, _IONBF, 0) —— 写一条落一条；
REM      ② 就是这里 —— 汇总行不存在就显式报 FAIL。 
REM    删掉这道闸，那个洞会立刻重新变成静默的。 
REM =====================================================================
:check_summary
findstr /B /C:"PASS=" %~1 >nul 2>nul
if errorlevel 1 (
    echo [FAIL] %~2 的输出里没有汇总行 PASS= —— 视为未通过
    echo        常见原因：stdout 缓冲区没被 flush（见本文件 :check_summary 注释）。 
    set FAIL=1
)
goto :eof
