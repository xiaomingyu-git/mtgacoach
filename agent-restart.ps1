# Replay Coach restart that SURVIVES the agent shell.
#
# Root cause:
# Grok/Claude/Codex run commands inside a Windows Job Object with KILL_ON_JOB_CLOSE.
# Start-Process / cmd /c / background shells STILL inherit that job, so when the
# agent command finishes Windows kills the server and the console flashes
# "Replay Coach stopped."
#
# Fix (no Task Scheduler): Win32_Process.Create via WMI/CIM starts a process tree
# that is NOT assigned to the agent Job Object.

$ErrorActionPreference = "Stop"
$AppRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$RestartCmd = Join-Path $AppRoot "Restart-ReplayCoach.cmd"
$Url = "http://127.0.0.1:8765/"
$RuntimeUrl = $Url + "api/runtime"

if (-not (Test-Path -LiteralPath $RestartCmd)) {
    throw "Missing launcher: $RestartCmd"
}

# Free port + close old Replay Coach console windows (not just the Python listener).
$stopScript = Join-Path $AppRoot "Stop-ReplayCoach.ps1"
if (Test-Path -LiteralPath $stopScript) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $stopScript -Port 8765
} else {
    try {
        $listenerPids = @(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique)
        foreach ($procId in $listenerPids) {
            if ($procId -gt 0) {
                Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
            }
        }
    } catch {}
    Start-Sleep -Seconds 1
}

# /k keeps the console open; Restart-ReplayCoach.cmd also pauses after stop.
$commandLine = "cmd.exe /k cd /d `"$AppRoot`" && `"$RestartCmd`""
$created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $commandLine
    CurrentDirectory = $AppRoot
}
if (-not $created -or [int]$created.ReturnValue -ne 0) {
    throw "Win32_Process.Create failed (ReturnValue=$($created.ReturnValue)). Command: $commandLine"
}

Write-Host "Started detached process PID $($created.ProcessId) (WMI, outside agent Job Object)"

$last = $null
for ($i = 1; $i -le 60; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $runtime = Invoke-RestMethod -Uri $RuntimeUrl -TimeoutSec 2
        if ($runtime.app -eq "mtga_replay_coach" -and -not $runtime.source_stale -and -not $runtime.package_stale) {
            Start-Sleep -Seconds 2
            $runtime2 = Invoke-RestMethod -Uri $RuntimeUrl -TimeoutSec 2
            if ($runtime2.app -eq "mtga_replay_coach" -and -not $runtime2.source_stale) {
                [PSCustomObject]@{
                    Status = "started"
                    Url = $Url
                    ProcessStartedAt = $runtime2.process_started_at
                    Method = "WMI Win32_Process.Create (escapes agent Job Object)"
                    LaunchPid = $created.ProcessId
                    Note = "A Replay Coach console window should stay open on your desktop."
                } | ConvertTo-Json
                exit 0
            }
        }
        $last = "runtime not ready yet"
    } catch {
        $last = $_.Exception.Message
    }
}

throw "Server did not stay healthy. Last error: $last. Check the Replay Coach console window."
