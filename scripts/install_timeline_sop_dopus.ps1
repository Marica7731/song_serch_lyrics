[CmdletBinding()]
param(
    [string]$AppDataRoot = (Join-Path $env:APPDATA 'GPSoftware\Directory Opus'),
    [string]$ToolbarPath = '',
    [string]$BackupRoot = 'G:\codex-work\_timeline_sop_backups'
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$commandName = '时间线编号SOP'
$repoCommand = Join-Path $repoRoot "dopus_user_commands\$commandName.ouc"
$batchFile = Join-Path $repoRoot 'run_timeline_number_sop.bat'
$userCommands = Join-Path $AppDataRoot 'UserCommands'

if (-not (Test-Path -LiteralPath $repoCommand -PathType Leaf)) {
    throw "Repository DOpus command template is missing: $repoCommand"
}
if (-not (Test-Path -LiteralPath $batchFile -PathType Leaf)) {
    throw "Timeline SOP launcher is missing: $batchFile"
}
if ([string]::IsNullOrWhiteSpace($ToolbarPath)) {
    $candidates = @(
        (Join-Path $AppDataRoot 'Buttons\应用.dop'),
        (Join-Path $AppDataRoot 'Buttons\Applications.dop')
    )
    $existingCandidates = @($candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf })
    if ($existingCandidates.Count -gt 1) {
        throw "Multiple existing DOpus toolbars were found. Pass -ToolbarPath for the one existing toolbar to update; no toolbar was changed or created."
    }
    if ($existingCandidates.Count -eq 1) {
        $ToolbarPath = $existingCandidates[0]
    }
}
if ([string]::IsNullOrWhiteSpace($ToolbarPath) -or -not (Test-Path -LiteralPath $ToolbarPath -PathType Leaf)) {
    throw "Pass -ToolbarPath for an existing DOpus toolbar under $AppDataRoot; this installer never creates a toolbar."
}
$ToolbarPath = (Resolve-Path -LiteralPath $ToolbarPath).Path

$candidateToolbarPaths = @(
    (Join-Path $AppDataRoot 'Buttons\应用.dop'),
    (Join-Path $AppDataRoot 'Buttons\Applications.dop')
)
foreach ($candidatePath in $candidateToolbarPaths) {
    if (-not (Test-Path -LiteralPath $candidatePath -PathType Leaf) -or
        [string]::Equals((Resolve-Path -LiteralPath $candidatePath).Path, $ToolbarPath, [System.StringComparison]::OrdinalIgnoreCase)) {
        continue
    }
    $candidateXml = [System.Xml.XmlDocument]::new()
    try {
        $candidateXml.Load($candidatePath)
    } catch {
        throw "Could not validate the other existing toolbar before editing $ToolbarPath`: $candidatePath"
    }
    $duplicateButtons = @($candidateXml.SelectNodes("/toolbar/buttons/button[label='$commandName']"))
    if ($duplicateButtons.Count -gt 0) {
        throw "The $commandName button already exists in another toolbar; refusing to create a duplicate: $candidatePath"
    }
}

$repoHash = (Get-FileHash -LiteralPath $repoCommand -Algorithm SHA256).Hash
$installedCommand = Join-Path $userCommands "$commandName.ouc"
if (Test-Path -LiteralPath $installedCommand -PathType Leaf) {
    $installedHash = (Get-FileHash -LiteralPath $installedCommand -Algorithm SHA256).Hash
    if ($installedHash -ne $repoHash) {
        throw "An installed command with local edits already exists; it was left untouched: $installedCommand"
    }
}

$toolbarBytes = [System.IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $ToolbarPath).Path)
$toolbarHash = [System.Security.Cryptography.SHA256]::HashData($toolbarBytes)
$toolbarHashText = [Convert]::ToHexString($toolbarHash)
$encoding = [System.Text.UTF8Encoding]::new($false, $true)
$hasUtf8Bom = $toolbarBytes.Length -ge 3 -and $toolbarBytes[0] -eq 0xEF -and $toolbarBytes[1] -eq 0xBB -and $toolbarBytes[2] -eq 0xBF
$textOffset = if ($hasUtf8Bom) { 3 } else { 0 }
$toolbarText = $encoding.GetString($toolbarBytes, $textOffset, $toolbarBytes.Length - $textOffset)
$newline = if ($toolbarText.Contains("`r`n")) { "`r`n" } else { "`n" }
$xml = [System.Xml.XmlDocument]::new()
$xml.PreserveWhitespace = $true
$xml.LoadXml($toolbarText)
$existingButtons = @($xml.SelectNodes("/toolbar/buttons/button[label='$commandName']"))
if ($existingButtons.Count -gt 1) {
    throw "The active toolbar contains duplicate $commandName buttons; it was left untouched."
}
if ($existingButtons.Count -eq 1) {
    $button = $existingButtons[0]
    $instruction = [string]$button.SelectSingleNode('function/instruction')?.InnerText
    if ($instruction -ne $commandName) {
        throw "The existing $commandName toolbar button points elsewhere; it was left untouched."
    }
    $newToolbarText = $null
} else {
    if ($xml.DocumentElement.Name -ne 'toolbar' -or -not $xml.SelectSingleNode('/toolbar/buttons')) {
        throw "Unexpected DOpus toolbar XML structure: $ToolbarPath"
    }
    $closingTag = '</buttons>'
    $closingTagAt = $toolbarText.LastIndexOf($closingTag, [System.StringComparison]::Ordinal)
    if ($closingTagAt -lt 0) {
        throw "Could not find the active toolbar's button-list closing tag: $ToolbarPath"
    }
    $lineStart = $toolbarText.LastIndexOf("`n", [Math]::Max(0, $closingTagAt - 1)) + 1
    $linePrefix = $toolbarText.Substring($lineStart, $closingTagAt - $lineStart)
    if ($linePrefix -match '^[\t ]*$') {
        $insertAt = $lineStart
        $closingIndent = $linePrefix
        $leadingNewline = ''
    } else {
        $insertAt = $closingTagAt
        $closingIndent = ''
        $leadingNewline = $newline
    }
    $buttonIndent = $closingIndent + "`t"
    $buttonLines = @(
        "${buttonIndent}<button backcol=`"none`" display=`"both`" label_pos=`"right`" textcol=`"none`">",
        "${buttonIndent}`t<label>$commandName</label>",
        "${buttonIndent}`t<tip>输入 DaVinci 时间线编号；并行运行渲染、自动语音识别、私库发送、Biliup 草稿上传和歌单整合；不会自动投稿。</tip>",
        "${buttonIndent}`t<icon1>#usercommand</icon1>",
        "${buttonIndent}`t<function type=`"normal`">",
        "${buttonIndent}`t`t<instruction>$commandName</instruction>",
        "${buttonIndent}`t</function>",
        "${buttonIndent}</button>"
    )
    $buttonXml = $buttonLines -join $newline
    $newToolbarText = $toolbarText.Insert($insertAt, $leadingNewline + $buttonXml + $newline + $closingIndent)
    $verifiedXml = [System.Xml.XmlDocument]::new()
    $verifiedXml.LoadXml($newToolbarText)
    $verifiedButtons = @($verifiedXml.SelectNodes("/toolbar/buttons/button[label='$commandName']"))
    if ($verifiedButtons.Count -ne 1 -or [string]$verifiedButtons[0].SelectSingleNode('function/instruction').InnerText -ne $commandName) {
        throw 'The prepared toolbar edit did not produce exactly one correct timeline button.'
    }
}

$backupDir = Join-Path $BackupRoot (Get-Date -Format 'yyyyMMddTHHmmssfff')
New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
Copy-Item -LiteralPath $ToolbarPath -Destination (Join-Path $backupDir ([IO.Path]::GetFileName($ToolbarPath)))
if (Test-Path -LiteralPath $installedCommand -PathType Leaf) {
    Copy-Item -LiteralPath $installedCommand -Destination (Join-Path $backupDir "$commandName.ouc")
}

$createdInstalledCommand = $false
$temporaryToolbar = "$ToolbarPath.timeline-sop.tmp"
try {
    if (-not (Test-Path -LiteralPath $installedCommand -PathType Leaf)) {
        New-Item -ItemType Directory -Force -Path $userCommands | Out-Null
        Copy-Item -LiteralPath $repoCommand -Destination $installedCommand
        $createdInstalledCommand = $true
    }
    $currentToolbarBytes = [System.IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $ToolbarPath).Path)
    $currentToolbarHashText = [Convert]::ToHexString([System.Security.Cryptography.SHA256]::HashData($currentToolbarBytes))
    if ($currentToolbarHashText -ne $toolbarHashText) {
        throw 'The DOpus toolbar changed during installation; the toolbar edit was cancelled.'
    }
    if ($null -ne $newToolbarText) {
        [System.IO.File]::WriteAllText($temporaryToolbar, $newToolbarText, [System.Text.UTF8Encoding]::new($hasUtf8Bom))
        Move-Item -LiteralPath $temporaryToolbar -Destination $ToolbarPath -Force
    }
} catch {
    if (Test-Path -LiteralPath $temporaryToolbar) {
        Remove-Item -LiteralPath $temporaryToolbar -Force
    }
    if ($createdInstalledCommand -and (Test-Path -LiteralPath $installedCommand -PathType Leaf)) {
        $currentInstalledHash = (Get-FileHash -LiteralPath $installedCommand -Algorithm SHA256).Hash
        if ($currentInstalledHash -eq $repoHash) {
            Remove-Item -LiteralPath $installedCommand -Force
        }
    }
    throw
}

$finalToolbar = [System.Xml.XmlDocument]::new()
$finalToolbar.Load($ToolbarPath)
$finalCount = @($finalToolbar.SelectNodes("/toolbar/buttons/button[label='$commandName']")).Count
if ($finalCount -ne 1) {
    throw "Installation finished but toolbar readback found $finalCount $commandName buttons. Backup: $backupDir"
}
if ((Get-FileHash -LiteralPath $installedCommand -Algorithm SHA256).Hash -ne $repoHash) {
    throw "Installation finished but UserCommand readback differs from repository template. Backup: $backupDir"
}

Write-Host "Installed $commandName to $ToolbarPath and $installedCommand."
Write-Host "Verified toolbar button count: $finalCount."
Write-Host "Rollback backup: $backupDir"
