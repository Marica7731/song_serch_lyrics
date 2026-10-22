[CmdletBinding()]
param(
    [string]$AppDataRoot = (Join-Path $env:APPDATA 'GPSoftware\Directory Opus'),
    [string]$ToolbarPath = '',
    [string]$BackupRoot = 'G:\codex-work\_asr_timestamp_dopus_backups'
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$commandName = 'ASR时间戳批量识别'
$repoCommand = Join-Path $repoRoot "dopus_user_commands\$commandName.ouc"
$batchFile = Join-Path $repoRoot 'run_asr_only_gpt_timestamp_batch.bat'
$userCommands = Join-Path $AppDataRoot 'UserCommands'

if (-not (Test-Path -LiteralPath $repoCommand -PathType Leaf) -or -not (Test-Path -LiteralPath $batchFile -PathType Leaf)) {
    throw 'ASR timestamp batch command or launcher is missing.'
}
if ([string]::IsNullOrWhiteSpace($ToolbarPath)) {
    $candidates = @((Join-Path $AppDataRoot 'Buttons\应用.dop'), (Join-Path $AppDataRoot 'Buttons\Applications.dop'))
    $existing = @($candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf })
    if ($existing.Count -gt 1) { throw 'Multiple existing toolbars found; pass -ToolbarPath for the existing toolbar to update.' }
    if ($existing.Count -eq 1) { $ToolbarPath = $existing[0] }
}
if ([string]::IsNullOrWhiteSpace($ToolbarPath) -or -not (Test-Path -LiteralPath $ToolbarPath -PathType Leaf)) {
    throw "Pass -ToolbarPath for an existing toolbar under $AppDataRoot; this installer never creates a toolbar."
}
$ToolbarPath = (Resolve-Path -LiteralPath $ToolbarPath).Path

foreach ($otherPath in @((Join-Path $AppDataRoot 'Buttons\应用.dop'), (Join-Path $AppDataRoot 'Buttons\Applications.dop'))) {
    if (-not (Test-Path -LiteralPath $otherPath -PathType Leaf) -or [string]::Equals((Resolve-Path -LiteralPath $otherPath).Path, $ToolbarPath, [StringComparison]::OrdinalIgnoreCase)) { continue }
    $otherXml = [System.Xml.XmlDocument]::new()
    $otherXml.Load($otherPath)
    if (@($otherXml.SelectNodes("/toolbar/buttons/button[label='$commandName']")).Count -gt 0) {
        throw "The $commandName button already exists in another toolbar; no files were changed: $otherPath"
    }
}

$repoHash = (Get-FileHash -LiteralPath $repoCommand -Algorithm SHA256).Hash
$installedCommand = Join-Path $userCommands "$commandName.ouc"
if (Test-Path -LiteralPath $installedCommand -PathType Leaf) {
    if ((Get-FileHash -LiteralPath $installedCommand -Algorithm SHA256).Hash -ne $repoHash) {
        throw "An installed command with local edits already exists; it was left untouched: $installedCommand"
    }
}

$toolbarBytes = [System.IO.File]::ReadAllBytes($ToolbarPath)
$toolbarHash = [Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData($toolbarBytes))
$hasBom = $toolbarBytes.Length -ge 3 -and $toolbarBytes[0] -eq 0xEF -and $toolbarBytes[1] -eq 0xBB -and $toolbarBytes[2] -eq 0xBF
$offset = if ($hasBom) { 3 } else { 0 }
$encoding = [System.Text.UTF8Encoding]::new($false, $true)
$toolbarText = $encoding.GetString($toolbarBytes, $offset, $toolbarBytes.Length - $offset)
$newline = if ($toolbarText.Contains("`r`n")) { "`r`n" } else { "`n" }
$xml = [System.Xml.XmlDocument]::new()
$xml.PreserveWhitespace = $true
$xml.LoadXml($toolbarText)
$existingButtons = @($xml.SelectNodes("/toolbar/buttons/button[label='$commandName']"))
if ($existingButtons.Count -gt 1) { throw "The active toolbar contains duplicate $commandName buttons; it was left untouched." }
$newToolbarText = $null
if ($existingButtons.Count -eq 1) {
    $instruction = [string]$existingButtons[0].SelectSingleNode('function/instruction')?.InnerText
    if ($instruction -ne $commandName) { throw "The existing $commandName toolbar button points elsewhere; it was left untouched." }
} else {
    if ($xml.DocumentElement.Name -ne 'toolbar' -or -not $xml.SelectSingleNode('/toolbar/buttons')) { throw "Unexpected DOpus toolbar XML structure: $ToolbarPath" }
    $closingTag = '</buttons>'
    $closingAt = $toolbarText.LastIndexOf($closingTag, [StringComparison]::Ordinal)
    if ($closingAt -lt 0) { throw 'Could not find the active toolbar button-list closing tag.' }
    $lineStart = $toolbarText.LastIndexOf("`n", [Math]::Max(0, $closingAt - 1)) + 1
    $linePrefix = $toolbarText.Substring($lineStart, $closingAt - $lineStart)
    if ($linePrefix -match '^[\t ]*$') { $insertAt = $lineStart; $indent = $linePrefix; $leading = '' } else { $insertAt = $closingAt; $indent = ''; $leading = $newline }
    $tab = $indent + "`t"
    $button = @(
        "${tab}<button backcol=`"none`" display=`"both`" label_pos=`"right`" textcol=`"none`">",
        "${tab}`t<label>$commandName</label>",
        "${tab}`t<tip>输入多个 BV 号；依次续跑 ASR、GPT 识别、私库归档与飞书文件发送。</tip>",
        "${tab}`t<icon1>#usercommand</icon1>",
        "${tab}`t<function type=`"normal`">",
        "${tab}`t`t<instruction>$commandName</instruction>",
        "${tab}`t</function>",
        "${tab}</button>"
    ) -join $newline
    $newToolbarText = $toolbarText.Insert($insertAt, $leading + $button + $newline + $indent)
    $check = [System.Xml.XmlDocument]::new(); $check.LoadXml($newToolbarText)
    $checkButtons = @($check.SelectNodes("/toolbar/buttons/button[label='$commandName']"))
    if ($checkButtons.Count -ne 1 -or [string]$checkButtons[0].SelectSingleNode('function/instruction').InnerText -ne $commandName) { throw 'Prepared toolbar edit failed validation.' }
}

$backupDir = Join-Path $BackupRoot (Get-Date -Format 'yyyyMMddTHHmmssfff')
New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
Copy-Item -LiteralPath $ToolbarPath -Destination (Join-Path $backupDir ([IO.Path]::GetFileName($ToolbarPath)))
if (Test-Path -LiteralPath $installedCommand -PathType Leaf) { Copy-Item -LiteralPath $installedCommand -Destination (Join-Path $backupDir "$commandName.ouc") }
$createdCommand = $false
$temporaryToolbar = "$ToolbarPath.asr-timestamp.tmp"
try {
    if (-not (Test-Path -LiteralPath $installedCommand -PathType Leaf)) {
        New-Item -ItemType Directory -Force -Path $userCommands | Out-Null
        Copy-Item -LiteralPath $repoCommand -Destination $installedCommand
        $createdCommand = $true
    }
    $currentHash = [Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData([System.IO.File]::ReadAllBytes($ToolbarPath)))
    if ($currentHash -ne $toolbarHash) { throw 'The active toolbar changed during installation; the edit was cancelled.' }
    if ($null -ne $newToolbarText) {
        [System.IO.File]::WriteAllText($temporaryToolbar, $newToolbarText, [System.Text.UTF8Encoding]::new($hasBom))
        Move-Item -LiteralPath $temporaryToolbar -Destination $ToolbarPath -Force
    }
} catch {
    if (Test-Path -LiteralPath $temporaryToolbar) { Remove-Item -LiteralPath $temporaryToolbar -Force }
    if ($createdCommand -and (Test-Path -LiteralPath $installedCommand -PathType Leaf) -and (Get-FileHash -LiteralPath $installedCommand -Algorithm SHA256).Hash -eq $repoHash) { Remove-Item -LiteralPath $installedCommand -Force }
    throw
}

$finalXml = [System.Xml.XmlDocument]::new(); $finalXml.Load($ToolbarPath)
$count = @($finalXml.SelectNodes("/toolbar/buttons/button[label='$commandName']")).Count
if ($count -ne 1 -or (Get-FileHash -LiteralPath $installedCommand -Algorithm SHA256).Hash -ne $repoHash) { throw "Install readback failed. Backup: $backupDir" }
Write-Host "Installed and verified $commandName in $ToolbarPath."
Write-Host "Installed UserCommand: $installedCommand"
Write-Host "Backup: $backupDir"
