[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
Write-Error "Legacy start is disabled. The timeline SOP no longer starts a dedicated Chrome browser; see docs/timeline-number-sop.md. No browser or service was started."
