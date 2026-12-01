# PowerShell 5.1 installer for DeskPilot Desktop Shortcut (DeskPilot.lnk)
# Creates a zero-console-window shortcut launching DeskPilot's 0-MB VRAM Tkinter Control Center.
[CmdletBinding()]
param(
    [switch]$StartMenu
)

$ErrorActionPreference = "Stop"

$RepoRoot   = Split-Path -Parent $PSScriptRoot
$PyExe      = "E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
$PywExe     = "E:\Anaconda\Anaconda3\envs\deskpilot\pythonw.exe"
$IconPath   = Join-Path $RepoRoot "deskpilot\assets\deskpilot.ico"
$Arguments  = "-X utf8 -B -s -E -m deskpilot.ui"

if (-not (Test-Path $PyExe)) {
    Write-Error "Python executable not found: $PyExe"
    exit 1
}
if (-not (Test-Path $PywExe)) {
    Write-Error "Pythonw executable not found: $PywExe"
    exit 1
}

# 1. Ensure multi-size deskpilot.ico exists
if (-not (Test-Path $IconPath)) {
    Write-Host "[Shortcut] Generating multi-size application icon..."
    & $PyExe -X utf8 -B -s -E -m deskpilot.ui.icon
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to generate deskpilot.ico (exit=$LASTEXITCODE)"
        exit $LASTEXITCODE
    }
}

if (-not (Test-Path $IconPath)) {
    Write-Error "Icon file still missing after generation: $IconPath"
    exit 1
}

$WshShell = New-Object -ComObject WScript.Shell

function New-DeskPilotShortcut {
    param([string]$ShortcutPath)
    $parentDir = Split-Path -Parent $ShortcutPath
    if (-not (Test-Path $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }
    $sc = $WshShell.CreateShortcut($ShortcutPath)
    $sc.TargetPath       = $PywExe
    $sc.Arguments        = $Arguments
    $sc.WorkingDirectory = $RepoRoot
    $sc.IconLocation     = "$IconPath,0"
    $sc.Description      = "DeskPilot 零显存桌面控制中心"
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

# Verify created shortcut properties
$verify = $WshShell.CreateShortcut($DesktopLnk)
Write-Host ("[Verify] TargetPath       : {0}" -f $verify.TargetPath)
Write-Host ("[Verify] Arguments        : {0}" -f $verify.Arguments)
Write-Host ("[Verify] WorkingDirectory : {0}" -f $verify.WorkingDirectory)
Write-Host ("[Verify] IconLocation     : {0}" -f $verify.IconLocation)
exit 0
