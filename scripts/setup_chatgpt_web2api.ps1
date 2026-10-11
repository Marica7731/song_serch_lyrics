[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$sourceRoot = 'G:\codex-work\chatgpt-web2api'
$venvRoot = 'G:\codex-work\chatgpt-web2api-venv'
$dataRoot = 'G:\codex-work\chatgpt-web2api-data'
$pipCache = 'G:\codex-work\pip-cache'
$profileRoot = Join-Path $dataRoot 'chrome-profile'
$bridgeConfig = 'G:\codex-work\chatgpt-web2api-config.json'
$pinnedCommit = '497527dceabfa3f95961e23c291e618c5570f1ac'
$origin = 'git@github.com:Octo-Lex/ChatGPT-Web2API.git'

function Invoke-CheckedGit {
    param([Parameter(Mandatory)][string[]]$Arguments)
    & git -C $sourceRoot @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Git failed with exit code ${LASTEXITCODE}: $($Arguments -join ' ')"
    }
}

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw 'Git is required to install the pinned ChatGPT browser bridge.'
}
if (-not (Test-Path -LiteralPath $sourceRoot -PathType Container)) {
    & git clone --filter=blob:none $origin $sourceRoot
    if ($LASTEXITCODE -ne 0) { throw "Could not clone the ChatGPT browser bridge (exit $LASTEXITCODE)." }
}
if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot '.git'))) {
    throw "The existing bridge source path is not a Git repository; it was left untouched: $sourceRoot"
}
$actualOrigin = (& git -C $sourceRoot remote get-url origin).Trim()
if ($LASTEXITCODE -ne 0 -or $actualOrigin -notmatch '(^|/|:)Octo-Lex/ChatGPT-Web2API\.git$') {
    throw "The bridge source origin is not the expected upstream; it was left untouched: $actualOrigin"
}
$dirty = @(& git -C $sourceRoot status --porcelain)
if ($LASTEXITCODE -ne 0) { throw 'Could not inspect the bridge source status.' }
if ($dirty.Count -gt 0) {
    throw "The pinned bridge source has local modifications; setup will not overwrite them: $sourceRoot"
}
$currentCommit = (& git -C $sourceRoot rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Could not read the bridge source commit.' }
if ($currentCommit -ne $pinnedCommit) {
    & git -C $sourceRoot fetch --no-tags origin $pinnedCommit
    if ($LASTEXITCODE -ne 0) { throw "Could not fetch the pinned bridge commit (exit $LASTEXITCODE)." }
    Invoke-CheckedGit -Arguments @('checkout', '--detach', $pinnedCommit)
}

$pythonLauncher = Get-Command py -ErrorAction SilentlyContinue
if (-not $pythonLauncher) { throw 'Python 3.11 launcher is required (py -3.11). The bridge source was preserved.' }
if (-not (Test-Path -LiteralPath (Join-Path $venvRoot 'Scripts\python.exe'))) {
    & py -3.11 -m venv $venvRoot
    if ($LASTEXITCODE -ne 0) { throw "Could not create the G-drive bridge environment (exit $LASTEXITCODE)." }
}
$venvPython = Join-Path $venvRoot 'Scripts\python.exe'
New-Item -ItemType Directory -Force -Path $pipCache | Out-Null
$env:PIP_CACHE_DIR = $pipCache
& $venvPython -m pip install --disable-pip-version-check $sourceRoot
if ($LASTEXITCODE -ne 0) { throw "Could not install the pinned ChatGPT browser bridge (exit $LASTEXITCODE)." }

New-Item -ItemType Directory -Force -Path $dataRoot, $profileRoot | Out-Null

function Get-InstalledChromeExecutable {
    $candidates = @(
        (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe'),
        (Join-Path $env:LOCALAPPDATA 'Google\Chrome\Application\chrome.exe')
    ) | Where-Object { $_ }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Get-Item -LiteralPath $candidate).FullName
        }
    }
    throw 'Google Chrome was not found. Install Chrome or set chrome_path to its executable in the bridge configuration.'
}

if (-not (Test-Path -LiteralPath $bridgeConfig)) {
    $chromePath = Get-InstalledChromeExecutable
    $config = [ordered]@{
        port = 8080
        host = '127.0.0.1'
        cdp_port = 9222
        chrome_path = $chromePath
        user_data_dir = $profileRoot
        headless = $false
        default_model = 'auto'
        default_project_id = $null
        tab_mode = 'owned'
        parallel_tabs = $false
        mcp_session_pool_enabled = $false
        api_keys = @()
        request_timeout = 1800
        log_level = 'INFO'
    }
    $config | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $bridgeConfig -Encoding utf8
} else {
    $existing = Get-Content -LiteralPath $bridgeConfig -Raw -Encoding utf8 | ConvertFrom-Json
    if ($existing.host -ne '127.0.0.1' -or [int]$existing.port -ne 8080) {
        throw "Existing bridge config must bind to 127.0.0.1:8080; it was preserved: $bridgeConfig"
    }
    if ([string]$existing.user_data_dir -ne $profileRoot) {
        throw "Existing bridge config uses a different browser profile; it was preserved: $bridgeConfig"
    }
    if ([string]$existing.chrome_path -eq 'auto' -or [string]::IsNullOrWhiteSpace([string]$existing.chrome_path)) {
        $existing.chrome_path = Get-InstalledChromeExecutable
        $existing | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $bridgeConfig -Encoding utf8
    }
}

$localConfig = Join-Path $repoRoot 'config\timeline_sop.local.json'
if (-not (Test-Path -LiteralPath $localConfig)) {
    $timelineConfig = [ordered]@{
        chatgpt_web2api_base_url = 'http://127.0.0.1:8080'
        chatgpt_project_id = ''
        chatgpt_web2api_python = $venvPython
        chatgpt_web2api_config = $bridgeConfig
    }
    $timelineConfig | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $localConfig -Encoding utf8
}

Write-Host "Installed ChatGPT-Web2API at pinned commit $pinnedCommit."
Write-Host "Bridge configuration: $bridgeConfig"
Write-Host "Timeline SOP local configuration: $localConfig"
Write-Host 'The private GitHub project identifier remains optional; the SOP verifies the one-time source-read marker before saving a final songlist.'
