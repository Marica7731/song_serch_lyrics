[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^BV[0-9A-Za-z]{10}$')]
    [string]$Bvid,

    [Parameter(Mandatory = $true)]
    [string]$RunRoot
)

$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -lt 7) {
    throw 'This launcher requires PowerShell 7 or newer.'
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$runsRoot = [System.IO.Path]::GetFullPath((Join-Path $repoRoot 'run_artifacts\single_video_timestamps'))
$selectedRun = [System.IO.Path]::GetFullPath($RunRoot)
$runsPrefix = $runsRoot.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar) + [System.IO.Path]::DirectorySeparatorChar
if (-not $selectedRun.StartsWith($runsPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "RunRoot must be inside $runsRoot."
}

$manifestPath = Join-Path $selectedRun 'run_manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "Existing run manifest is missing: $manifestPath"
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding utf8 | ConvertFrom-Json
if ($manifest.bvid -ne $Bvid -or ($manifest.run_id -and $manifest.run_id -ne (Split-Path $selectedRun -Leaf))) {
    throw 'BVID or run_id does not match the selected run directory.'
}
if ($manifest.status -notin @('incomplete', 'running')) {
    throw "ASR-only resume requires an incomplete run; found status '$($manifest.status)'."
}
$asrStatus = [string]$manifest.stages.asr.status
if ($asrStatus -notin @('failed', 'started', 'running')) {
    throw "ASR-only resume requires a failed or interrupted ASR stage; found '$asrStatus'."
}

$pythonLauncher = Get-Command py.exe -ErrorAction Stop
$workflow = Join-Path $repoRoot 'scripts\asr_only_gpt_timestamp.py'
Write-Host "PowerShell 7 ASR-only launch: run_id=$($manifest.run_id)"
& $pythonLauncher.Source -3.11 -X utf8 $workflow $Bvid --resume $selectedRun --asr-only
exit $LASTEXITCODE
