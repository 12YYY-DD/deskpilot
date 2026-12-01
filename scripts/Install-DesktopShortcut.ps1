# PowerShell 5.1 installer for DeskPilot Desktop Shortcut (DeskPilot.lnk)
# Defaults to native Qt 6.9.3 DeskPilot.exe (dist_qt\DeskPilot.exe); supports -LegacyTk fallback.
[CmdletBinding()]
param(
    [switch]$StartMenu,
    [switch]$LegacyTk
)

$ErrorActionPreference = "Stop"

$RepoRoot   = Split-Path -Parent $PSScriptRoot
$PyExe      = "E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
$PywExe     = "E:\Anaconda\Anaconda3\envs\deskpilot\pythonw.exe"
$QtExe      = Join-Path $RepoRoot "dist_qt\DeskPilot.exe"
$IconPath   = Join-Path $RepoRoot "deskpilot\assets\deskpilot.ico"

# 1. Ensure multi-size deskpilot.ico exists
if (-not (Test-Path $IconPath)) {
    Write-Host "[Shortcut] Generating multi-size application icon..."
    & $PyExe -X utf8 -B -s -E -m deskpilot.ui.icon
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to generate deskpilot.ico (exit=$LASTEXITCODE)"
        exit $LASTEXITCODE
    }
}

if ((-not $LegacyTk) -and (Test-Path $QtExe)) {
    $TargetPath = $QtExe
    $Arguments  = ""
    $Desc       = "DeskPilot 原生桌面控制中心 (Qt 6)"
} else {
    if (-not (Test-Path $PywExe)) {
        Write-Error "Pythonw executable not found: $PywExe"
        exit 1
    }
    $TargetPath = $PywExe
    $Arguments  = "-X utf8 -B -s -E -m deskpilot.ui"
    $Desc       = "DeskPilot 零显存桌面控制中心 (Tkinter)"
}

$WshShell = New-Object -ComObject WScript.Shell

function New-DeskPilotShortcut {
    param([string]$ShortcutPath)
    $parentDir = Split-Path -Parent $ShortcutPath
    if (-not (Test-Path $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }
    $sc = $WshShell.CreateShortcut($ShortcutPath)
    $sc.TargetPath       = $TargetPath
    $sc.Arguments        = $Arguments
    $sc.WorkingDirectory = $RepoRoot
    $sc.IconLocation     = "$IconPath,0"
    $sc.Description      = $Desc
    $sc.Save()
    Write-Host "[OK] Created shortcut: $ShortcutPath"
}

$DesktopDir = [Environment]::GetFolderPath("Desktop")
$DesktopLnk = Join-Path $DesktopDir "DeskPilot.lnk"
New-DeskPilotShortcut -ShortcutPath $DesktopLnk

if ($StartMenu) {
    $ProgramsDir = [Environment]::GetFolderPath("Programs")
    $StartMenuLnk = Join-Path $ProgramsDir "DeskPilot.lnk"
    New-DeskPilotShortcut -ShortcutPath $StartMenuLnk
}

$verify = $WshShell.CreateShortcut($DesktopLnk)
Write-Host ("[Verify] TargetPath       : {0}" -f $verify.TargetPath)
Write-Host ("[Verify] Arguments        : {0}" -f $verify.Arguments)
Write-Host ("[Verify] WorkingDirectory : {0}" -f $verify.WorkingDirectory)
Write-Host ("[Verify] IconLocation     : {0}" -f $verify.IconLocation)
exit 0
