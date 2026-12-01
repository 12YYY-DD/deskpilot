@echo off
chcp 65001 >nul
setlocal

echo ========================================================================
echo DeskPilot Phase 1 - Host Real Desktop Verification (Part B)
echo ========================================================================

set "REPO_ROOT=%~dp0"
set "PY_EXE=E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
set "DLL_PATH=%REPO_ROOT%deskpilot\_bin\deskcore.dll"

if not exist "%PY_EXE%" (
    echo [ERROR] Conda Python not found at: %PY_EXE%
    echo Please run Phase 1 environment setup first.
    pause
    exit /b 1
)

if not exist "%DLL_PATH%" (
    echo [INFO] deskcore.dll not found, building automatically...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO_ROOT%scripts\Build-Native.ps1"
    if errorlevel 1 (
        echo [ERROR] Build-Native.ps1 failed!
        pause
        exit /b 1
    )
)

echo.
echo [Step 1] Running Part A automated native self-check...
"%PY_EXE%" -X utf8 -B -s -E "%REPO_ROOT%tests\test_phase1_native.py"
if errorlevel 1 (
    echo [ERROR] Part A self-check failed!
    pause
    exit /b 1
)

echo.
echo [Step 2] Running Part B real host desktop benchmark + physical takeover check...
"%PY_EXE%" -X utf8 -B -s -E "%REPO_ROOT%tests\test_phase1_native.py" --host-check
if errorlevel 1 (
    echo [ERROR] Part B host check failed!
    pause
    exit /b 1
)

echo.
echo [DONE] All host verification checks completed. Press any key to exit.
pause >nul
endlocal
