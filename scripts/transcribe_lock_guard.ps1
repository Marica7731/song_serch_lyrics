[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$LockDir,

    [Parameter(Mandatory = $true)]
    [string]$TargetsFile,

    [int]$LegacyGraceMinutes = 5
)

$ErrorActionPreference = "Stop"

function Write-GuardStatus {
    param(
        [string]$Status,
        [string]$Message
    )
    Write-Output ($Status + "|" + $Message)
}

function Test-ProcessAlive {
    param([int]$ProcessId)
    if ($ProcessId -le 0) {
        return $false
    }
    return [bool](Get-Process -Id $ProcessId -ErrorAction SilentlyContinue)
}

function Get-OwnerProcessId {
    try {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
        if ($proc.ParentProcessId) {
            return [int]$proc.ParentProcessId
        }
    }
    catch {
        try {
            $proc = Get-WmiObject Win32_Process -Filter "ProcessId=$PID"
            if ($proc.ParentProcessId) {
                return [int]$proc.ParentProcessId
            }
        }
        catch {
            return [int]$PID
        }
    }
    return [int]$PID
}

function Get-RecordedPid {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        return 0
    }
    $raw = (Get-Content -LiteralPath $Path -ErrorAction SilentlyContinue -TotalCount 1)
    $pidValue = 0
    if ([int]::TryParse(($raw -as [string]).Trim(), [ref]$pidValue)) {
        return $pidValue
    }
    return 0
}

try {
    $lockParent = Split-Path -Parent $LockDir
    if (-not (Test-Path -LiteralPath $lockParent)) {
        New-Item -ItemType Directory -Path $lockParent -Force | Out-Null
    }

    $ownerPidPath = Join-Path $LockDir "owner_pid.txt"
    $startedPath = Join-Path $LockDir "started.txt"

    if (Test-Path -LiteralPath $LockDir) {
        $recordedPid = Get-RecordedPid -Path $ownerPidPath
        if ($recordedPid -gt 0) {
            if (Test-ProcessAlive -ProcessId $recordedPid) {
                Write-GuardStatus "DUPLICATE" "active owner pid $recordedPid"
                exit 0
            }
            Remove-Item -LiteralPath $LockDir -Recurse -Force
        }
        else {
            $stampItem = if (Test-Path -LiteralPath $startedPath) {
                Get-Item -LiteralPath $startedPath
            }
            else {
                Get-Item -LiteralPath $LockDir
            }
            $age = (Get-Date) - $stampItem.LastWriteTime
            if ($age.TotalMinutes -le $LegacyGraceMinutes) {
                Write-GuardStatus "DUPLICATE" ("legacy lock age {0:N1} minutes" -f $age.TotalMinutes)
                exit 0
            }
            Remove-Item -LiteralPath $LockDir -Recurse -Force
        }
    }

    New-Item -ItemType Directory -Path $LockDir -ErrorAction Stop | Out-Null
    $ownerPid = Get-OwnerProcessId
    Set-Content -LiteralPath $startedPath -Value (Get-Date).ToString("yyyy-MM-dd HH:mm:ss.fff zzz") -Encoding UTF8
    Set-Content -LiteralPath $ownerPidPath -Value ([string]$ownerPid) -Encoding ASCII
    if (Test-Path -LiteralPath $TargetsFile) {
        Copy-Item -LiteralPath $TargetsFile -Destination (Join-Path $LockDir "targets.txt") -Force
    }
    Write-GuardStatus "ACQUIRED" "owner pid $ownerPid"
}
catch {
    Write-GuardStatus "ERROR" $_.Exception.Message
    exit 2
}
