@echo off
REM =====================================================================
REM  22/ OTA offline upgrader: run tests
REM
REM  This module is a zero-dependency Python CLI (prepare/verify/activate/
REM  rollback/status), not a C++ library. Tests drive the Python scripts
REM  directly and print the mandatory "PASS=n FAIL=n" trailer line.
REM =====================================================================
setlocal enabledelayedexpansion
cd /d "%~dp0\.."

set "PYEXE=%EMS_PYTHON%"
if "!PYEXE!"=="" set "PYEXE=python"

echo ============================================
echo  22/ OTA offline upgrader: test_ota.py
echo  python: !PYEXE!
echo ============================================

"!PYEXE!" tests\test_ota.py
if errorlevel 1 (
    echo [FAIL] 22\ OTA offline upgrader tests failed
    endlocal & exit /b 1
)
echo [OK] 22\ OTA offline upgrader tests passed
endlocal & exit /b 0
