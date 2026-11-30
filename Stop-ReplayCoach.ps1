# Stop Replay Coach server AND its console window(s).
# Killing only the Python listener leaves the old CMD on "Press any key to continue".
# This walks up to the launcher cmd.exe and taskkill /T's that tree.

param(
    [int]$Port = 8765
)

$ErrorActionPreference = "SilentlyContinue"

function Get-CimProcess([int]$ProcessId) {
    if ($ProcessId -le 0) { return $null }
    return Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue
}

function Get-ProtectedProcessIds {
    $protected = @{}
    $current = $PID
    $guard = 0
    while ($current -and $current -gt 0 -and $guard -lt 16) {
        $protected[$current] = $true
        $proc = Get-CimProcess -ProcessId $current
        if (-not $proc) { break }
        $current = [int]$proc.ParentProcessId
        $guard++
    }
    return $protected
}

function Get-LauncherRootId([int]$StartId) {
    $current = $StartId
    $bestCmd = $null
    $guard = 0
    $seen = @{}
    while ($current -and $current -gt 0 -and -not $seen.ContainsKey($current) -and $guard -lt 16) {
        $seen[$current] = $true
        $proc = Get-CimProcess -ProcessId $current
        if (-not $proc) { break }
        $name = [string]$proc.Name
        $cmd = [string]$proc.CommandLine
        if ($name -match '^(services\.exe|svchost\.exe|wininit\.exe|explorer\.exe|System)$') {
            break
        }
        if ($name -eq "cmd.exe" -and $cmd -match 'ReplayCoach|Restart-ReplayCoach|Start-ReplayCoach|Open Replay Coach|mtga_replay_coach') {
            $bestCmd = $current
        }
        if ($name -eq "cmd.exe" -and $cmd -match 'title Replay Coach') {
            $bestCmd = $current
        }
        $current = [int]$proc.ParentProcessId
        $guard++
    }
    if ($bestCmd) { return $bestCmd }
    return $StartId
}

function Stop-ProcessTree([int]$RootId, $protected) {
    if ($RootId -le 0) { return }
    if ($protected.ContainsKey($RootId)) { return }
    # /T kills the whole tree so the console never reaches `pause`.
    & taskkill.exe /F /T /PID $RootId 2>$null | Out-Null
    Write-Host "  closed process tree PID $RootId"
}

$protected = Get-ProtectedProcessIds
$roots = New-Object "System.Collections.Generic.HashSet[int]"

# 1) Trees owning the listen port.
$listenerIds = @()
try {
    $listenerIds = @(
        Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique
    )
} catch {}

foreach ($listenerId in $listenerIds) {
    if ($listenerId -and $listenerId -gt 0) {
        [void]$roots.Add((Get-LauncherRootId -StartId ([int]$listenerId)))
    }
}

# 2) Orphaned Replay Coach consoles stuck on "Press any key..." after a partial kill.
try {
    Get-CimInstance Win32_Process -Filter "Name = 'cmd.exe'" -ErrorAction SilentlyContinue | ForEach-Object {
        $cmd = [string]$_.CommandLine
        if ($cmd -match 'Restart-ReplayCoach\.cmd|Start-ReplayCoach\.cmd|Open Replay Coach\.cmd') {
            [void]$roots.Add([int]$_.ProcessId)
        }
    }
} catch {}

# 3) Any leftover mtga_replay_coach python processes.
try {
    Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue | ForEach-Object {
        $cmd = [string]$_.CommandLine
        if ($cmd -match 'mtga_replay_coach') {
            [void]$roots.Add((Get-LauncherRootId -StartId ([int]$_.ProcessId)))
        }
    }
} catch {}

if ($roots.Count -eq 0) {
    Write-Host "  no Replay Coach process found on port $Port"
} else {
    foreach ($root in $roots) {
        Stop-ProcessTree -RootId $root -protected $protected
    }
}

Start-Sleep -Seconds 1
exit 0
