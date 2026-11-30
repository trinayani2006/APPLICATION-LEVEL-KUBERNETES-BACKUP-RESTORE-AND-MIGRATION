param(
    [Parameter(Mandatory=$true)][string]$SourceContext,
    [Parameter(Mandatory=$true)][string]$TargetContext,
    [string]$SourceClass = 'standard',
    [string]$TargetClass = 'standard',
    [string]$Image = 'kube-recover:0.1.0'
)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    $runName = 'runs/live-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
    python -m kube_recover live-demo --source-context $SourceContext --target-context $TargetContext --source-class $SourceClass --target-class $TargetClass --image $Image --output $runName
    if ($LASTEXITCODE -ne 0) { throw 'Live migration failed; inspect saved evidence and cluster events' }
} finally { Pop-Location }
