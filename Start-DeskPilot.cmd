@echo off
chcp 65001 >nul
setlocal

echo ========================================================================
echo DeskPilot - Remote Voice/Visual Multi-Task Desktop Agent
echo ========================================================================

set "REPO_ROOT=%~dp0"
set "PY_EXE=E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
set "DLL_PATH=%REPO_ROOT%deskpilot\_bin\deskcore.dll"

if not exist "%PY_EXE%" (
    echo [ERROR] Conda Python not found at: %PY_EXE%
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

cd /d "%REPO_ROOT%"
"%PY_EXE%" -X utf8 -B -s -E -m deskpilot.main %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [EXIT] DeskPilot exited with code %RC%.
    pause
)
endlocal
exit /b %RC%
