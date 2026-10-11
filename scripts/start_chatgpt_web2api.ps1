[CmdletBinding()]
param(
    [ValidateRange(10, 300)]
    [int]$ReadyTimeoutSeconds = 120
)

$ErrorActionPreference = 'Stop'
$python = 'G:\codex-work\chatgpt-web2api-venv\Scripts\python.exe'
$config = 'G:\codex-work\chatgpt-web2api-config.json'
$workRoot = 'G:\codex-work\chatgpt-web2api-data'
$stdoutLog = Join-Path $workRoot 'bridge-stdout.log'
$stderrLog = Join-Path $workRoot 'bridge-stderr.log'
$healthUrl = 'http://127.0.0.1:8080/health'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "ChatGPT-Web2API is not installed. Run scripts\setup_chatgpt_web2api.ps1 first."
}
if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
    throw "ChatGPT-Web2API configuration is missing. Run scripts\setup_chatgpt_web2api.ps1 first."
}
New-Item -ItemType Directory -Force -Path $workRoot | Out-Null

function Get-BridgeHealth {
    try {
        return Invoke-RestMethod -Uri $healthUrl -Method Get -TimeoutSec 3
    } catch {
        return $null
    }
}

$health = Get-BridgeHealth
if (-not $health) {
    $process = Start-Process -FilePath $python `
        -ArgumentList @('-m', 'chatgpt_web2api', 'start', '--config', $config) `
        -WorkingDirectory $workRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog `
        -PassThru
    Write-Host "Started local ChatGPT browser bridge process $($process.Id)."
}

$deadline = [DateTime]::UtcNow.AddSeconds($ReadyTimeoutSeconds)
do {
    $health = Get-BridgeHealth
    if ($health -and $health.status -eq 'healthy') {
        Write-Host 'ChatGPT browser bridge is healthy on 127.0.0.1:8080.'
        exit 0
    }
    Start-Sleep -Seconds 2
} while ([DateTime]::UtcNow -lt $deadline)

if ($health) {
    $status = [string]$health.status
    throw "ChatGPT browser bridge is reachable but not healthy (status=$status). Check its dedicated browser login and logs under $workRoot."
}
throw "ChatGPT browser bridge did not become reachable within $ReadyTimeoutSeconds seconds. Check logs under $workRoot."
