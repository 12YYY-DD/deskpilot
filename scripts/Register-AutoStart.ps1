# PowerShell 5.1 Windows Task Scheduler registration script for DeskPilot
# Ensures interactive desktop visibility (InteractiveToken, NEVER Session 0),
# highest privileges (avoids UAC secure-desktop blackouts on game launchers),
# battery/AC operation, unlimited execution time (PT0S), and automatic crash restart.
[CmdletBinding()]
param(
    [ValidateSet("Install", "Uninstall", "Status", "DryRun")]
    [string]$Action = "Status",

    [string]$TaskName = "DeskPilot-Agent",

    [ValidateSet("DesktopClient", "HeadlessDaemon")]
    [string]$Mode = "DesktopClient",

    [string]$DesktopExe = "",

    [switch]$StartMinimized,

    [string]$PythonExe = "E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($DesktopExe)) {
    $DesktopExe = Join-Path $RepoRoot "dist_qt\DeskPilot.exe"
}
$UseStartMinimized = $true
if ($PSBoundParameters.ContainsKey("StartMinimized")) {
    $UseStartMinimized = [bool]$StartMinimized
}
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

function Escape-XmlText {
    param([string]$Value)
    if ($null -eq $Value) { return "" }
    return [System.Security.SecurityElement]::Escape($Value)
}

function New-DeskPilotTaskXml {
    param(
        [string]$UserId,
        [string]$CommandPath,
        [string]$Arguments,
        [string]$WorkDir
    )

    $escUser = Escape-XmlText $UserId
    $escCmd  = Escape-XmlText $CommandPath
    $escArgs = Escape-XmlText $Arguments
    $escDir  = Escape-XmlText $WorkDir
    $created = (Get-Date).ToString("yyyy-MM-ddTHH:mm:ss")
    $argsNode = if ([string]::IsNullOrWhiteSpace($escArgs)) { "" } else { "`n      <Arguments>$escArgs</Arguments>" }

    return @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Date>$created</Date>
    <Author>$escUser</Author>
    <Description>DeskPilot remote voice/visual multi-task desktop agent (InteractiveToken + HighestAvailable + 0 MB GPU VRAM)</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$escUser</UserId>
      <Delay>PT10S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$escUser</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$escCmd</Command>$argsNode
      <WorkingDirectory>$escDir</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
}

function Test-IsAdministrator {
    $id = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object System.Security.Principal.WindowsPrincipal($id)
    return $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
}

if ($Mode -eq "HeadlessDaemon") {
    $ExecCommand = $PythonExe
    $ExecArgs = "-X utf8 -B -s -E -m deskpilot.main"
} else {
    $ExecCommand = $DesktopExe
    $ExecArgs = if ($UseStartMinimized) { "--start-minimized" } else { "" }
}

$TaskXml = New-DeskPilotTaskXml -UserId $CurrentUser -CommandPath $ExecCommand -Arguments $ExecArgs -WorkDir $RepoRoot

if ($Action -eq "DryRun") {
    # Validate XML structure using .NET XML parser
    [xml]$Parsed = $TaskXml
    if ($null -eq $Parsed.Task) {
        Write-Error "Generated Task Scheduler XML is invalid."
        exit 1
    }
    Write-Output $TaskXml
    exit 0
}

if ($Action -eq "Status") {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        Write-Host "[Status] Scheduled task '$TaskName' is NOT installed."
        exit 0
    }
    $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
    Write-Host ("[Status] Task='{0}', State={1}, RunLevel={2}, LogonType={3}" -f `
        $existing.TaskName, $existing.State, $existing.Principal.RunLevel, $existing.Principal.LogonType)
    if ($null -ne $info) {
        Write-Host ("[Status] LastRunTime={0}, LastTaskResult={1}" -f $info.LastRunTime, $info.LastTaskResult)
    }
    exit 0
}

if ($Action -eq "Uninstall") {
    if (-not (Test-IsAdministrator)) {
        Write-Error "Uninstalling '$TaskName' requires an elevated Administrator PowerShell prompt."
        exit 1
    }
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        Write-Host "[Uninstall] Task '$TaskName' does not exist (nothing to remove)."
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[Uninstall] Removed scheduled task '$TaskName'."
    exit 0
}

if ($Action -eq "Install") {
    if (-not (Test-IsAdministrator)) {
        Write-Error "Installing HighestAvailable task '$TaskName' requires an elevated Administrator PowerShell prompt."
        exit 1
    }
    if (-not (Test-Path $ExecCommand)) {
        Write-Error "Executable not found for Mode='$Mode': $ExecCommand"
        exit 1
    }
    $TempXml = Join-Path $env:TEMP ("DeskPilot_Task_" + [Guid]::NewGuid().ToString("N") + ".xml")
    try {
        [System.IO.File]::WriteAllText($TempXml, $TaskXml, [System.Text.Encoding]::Unicode)
        & schtasks.exe /Create /TN $TaskName /XML $TempXml /F
        if ($LASTEXITCODE -ne 0) {
            Write-Error "schtasks /Create failed with exit code $LASTEXITCODE"
            exit $LASTEXITCODE
        }
        Write-Host "[Install] Successfully registered '$TaskName' (AtLogOn + InteractiveToken + HighestAvailable + PT0S)."
    }
    finally {
        if (Test-Path $TempXml) {
            Remove-Item -Path $TempXml -Force -ErrorAction SilentlyContinue
        }
    }
    exit 0
}
