# PowerShell 5.1 build script for DeskPilot C++20 native engine (deskcore.dll)
# Uses locked host toolchain: CMake + Ninja + MinGW-w64 GCC 13.1 (static runtime)
[CmdletBinding()]
param(
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$RepoRoot   = Split-Path -Parent $PSScriptRoot
$NativeDir  = Join-Path $RepoRoot "native"
$BuildDir   = Join-Path $NativeDir "build"
$OutBinDir  = Join-Path $RepoRoot "deskpilot\_bin"
$OutDllPath = Join-Path $OutBinDir "deskcore.dll"

$CMakeExe   = "D:\QT\Tools\CMake_64\bin\cmake.exe"
$NinjaExe   = "D:\QT\Tools\Ninja\ninja.exe"
$MingwBin   = "D:\QT\Tools\mingw1310_64\bin"
$GxxExe     = Join-Path $MingwBin "g++.exe"
$GccExe     = Join-Path $MingwBin "gcc.exe"
$ObjdumpExe = Join-Path $MingwBin "objdump.exe"

foreach ($tool in @($CMakeExe, $NinjaExe, $GxxExe, $ObjdumpExe)) {
    if (-not (Test-Path $tool)) {
        Write-Error "Required toolchain binary not found: $tool"
        exit 1
    }
}

if ($Clean -and (Test-Path $BuildDir)) {
    Remove-Item -Recurse -Force $BuildDir
}

if (-not (Test-Path $OutBinDir)) {
    New-Item -ItemType Directory -Path $OutBinDir -Force | Out-Null
}

# Prepend MinGW bin to PATH for build process only
$env:PATH = "$MingwBin;$env:PATH"

$sw = [System.Diagnostics.Stopwatch]::StartNew()

Write-Host "[Build-Native] Configuring CMake (Ninja + MinGW GCC 13.1 C++20)..."
& $CMakeExe `
    -S $NativeDir `
    -B $BuildDir `
    -G "Ninja" `
    "-DCMAKE_MAKE_PROGRAM=$NinjaExe" `
    "-DCMAKE_CXX_COMPILER=$GxxExe" `
    "-DCMAKE_BUILD_TYPE=Release"

if ($LASTEXITCODE -ne 0) {
    Write-Error "CMake configure failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

Write-Host "[Build-Native] Building deskcore.dll..."
& $CMakeExe --build $BuildDir --config Release
if ($LASTEXITCODE -ne 0) {
    Write-Error "CMake build failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

$BuiltDll = Join-Path $BuildDir "deskcore.dll"
if (-not (Test-Path $BuiltDll)) {
    Write-Error "Expected output DLL not found: $BuiltDll"
    exit 1
}

Copy-Item -Path $BuiltDll -Destination $OutDllPath -Force
$sw.Stop()

$DllInfo = Get-Item $OutDllPath
$SizeKB = [Math]::Round($DllInfo.Length / 1024.0, 2)
Write-Host ("[Build-Native] Built {0} ({1} KB) in {2:F2} s" -f $OutDllPath, $SizeKB, $sw.Elapsed.TotalSeconds)

# Verify static linkage: MUST NOT depend on any MinGW runtime DLLs
Write-Host "[Build-Native] Inspecting DLL import table via objdump..."
$Imports = & $ObjdumpExe -p $OutDllPath | Select-String -Pattern "DLL Name:"
$Forbidden = @()
foreach ($line in $Imports) {
    $dllName = ($line.ToString() -replace ".*DLL Name:\s*", "").Trim()
    Write-Host "  -> $dllName"
    if ($dllName -match "(?i)^(libgcc|libstdc\+\+|libwinpthread)") {
        $Forbidden += $dllName
    }
}

if ($Forbidden.Count -gt 0) {
    Write-Error ("Forbidden MinGW dynamic runtime dependencies detected: " + ($Forbidden -join ", "))
    exit 2
}

Write-Host "[Build-Native] Static runtime verification PASSED (0 MinGW dynamic DLL dependencies)."
exit 0
