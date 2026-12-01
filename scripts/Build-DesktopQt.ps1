# PowerShell 5.1 build & deployment script for DeskPilot Qt 6.9.3 Desktop Client (DeskPilot.exe)
# Toolchain: CMake + Ninja + MinGW-w64 GCC 13.1 (C++20) + Qt 6.9.3 MinGW Kit + windeployqt
[CmdletBinding()]
param(
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$RepoRoot    = Split-Path -Parent $PSScriptRoot
$QtSrcDir    = Join-Path $RepoRoot "desktop_qt"
$BuildDir    = Join-Path $QtSrcDir "build"
$DistDir     = Join-Path $RepoRoot "dist_qt"
$IconSrc     = Join-Path $RepoRoot "deskpilot\assets\deskpilot.ico"

$CMakeExe    = "D:\QT\Tools\CMake_64\bin\cmake.exe"
$NinjaExe    = "D:\QT\Tools\Ninja\ninja.exe"
$MingwBin    = "D:\QT\Tools\mingw1310_64\bin"
$GxxExe      = Join-Path $MingwBin "g++.exe"
$QtKitRoot   = "D:\QT\6.9.3\mingw_64"
$QtBinDir    = Join-Path $QtKitRoot "bin"
$WinDeploy   = Join-Path $QtBinDir "windeployqt.exe"

foreach ($tool in @($CMakeExe, $NinjaExe, $GxxExe, $WinDeploy)) {
    if (-not (Test-Path $tool)) {
        Write-Error "Required Qt/MinGW toolchain binary not found: $tool"
        exit 1
    }
}

if (-not (Test-Path $IconSrc)) {
    Write-Host "[Build-DesktopQt] Generating deskpilot.ico..."
    & "E:\Anaconda\Anaconda3\envs\deskpilot\python.exe" -X utf8 -B -s -E -m deskpilot.ui.icon
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to generate deskpilot.ico"
        exit $LASTEXITCODE
    }
}

if ($Clean -and (Test-Path $BuildDir)) {
    Remove-Item -Recurse -Force $BuildDir
}

# Prepend MinGW & Qt bin to PATH for build + windeployqt only
$env:PATH = "$QtBinDir;$MingwBin;$env:PATH"

$sw = [System.Diagnostics.Stopwatch]::StartNew()

Write-Host "[Build-DesktopQt] Configuring CMake (Ninja + MinGW GCC 13.1 C++20 + Qt 6.9.3)..."
& $CMakeExe `
    -S $QtSrcDir `
    -B $BuildDir `
    -G "Ninja" `
    "-DCMAKE_MAKE_PROGRAM=$NinjaExe" `
    "-DCMAKE_CXX_COMPILER=$GxxExe" `
    "-DCMAKE_PREFIX_PATH=$QtKitRoot" `
    "-DCMAKE_BUILD_TYPE=Release"

if ($LASTEXITCODE -ne 0) {
    Write-Error "CMake configure failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

Write-Host "[Build-DesktopQt] Building DeskPilot.exe..."
& $CMakeExe --build $BuildDir --config Release
if ($LASTEXITCODE -ne 0) {
    Write-Error "CMake build failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

$BuiltExe = Join-Path $BuildDir "DeskPilot.exe"
if (-not (Test-Path $BuiltExe)) {
    Write-Error "Expected DeskPilot.exe not found at $BuiltExe"
    exit 1
}

if (-not (Test-Path $DistDir)) {
    New-Item -ItemType Directory -Path $DistDir -Force | Out-Null
}

$DistExe = Join-Path $DistDir "DeskPilot.exe"
Copy-Item -Path $BuiltExe -Destination $DistExe -Force
Copy-Item -Path $IconSrc -Destination (Join-Path $DistDir "deskpilot.ico") -Force

Write-Host "[Build-DesktopQt] Deploying Qt 6.9.3 runtime via windeployqt..."
& $WinDeploy --release --no-translations --no-opengl-sw --dir $DistDir $DistExe
if ($LASTEXITCODE -ne 0) {
    Write-Error "windeployqt failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

# Ensure MinGW runtime DLLs are present alongside DeskPilot.exe
foreach ($rtDll in @("libgcc_s_seh-1.dll", "libstdc++-6.dll", "libwinpthread-1.dll")) {
    $srcDll = Join-Path $MingwBin $rtDll
    $dstDll = Join-Path $DistDir $rtDll
    if ((Test-Path $srcDll) -and (-not (Test-Path $dstDll))) {
        Copy-Item -Path $srcDll -Destination $dstDll -Force
    }
}

$sw.Stop()
$ExeInfo = Get-Item $DistExe
$SizeKB = [Math]::Round($ExeInfo.Length / 1024.0, 2)
Write-Host ("[Build-DesktopQt] Deployed {0} ({1} KB) in {2:F2} s" -f $DistExe, $SizeKB, $sw.Elapsed.TotalSeconds)
exit 0
