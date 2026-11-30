$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    python -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) { throw 'Tests failed' }
    $runName = 'runs/smoke-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
    python -m kube_recover evaluate --trials 2 --probes 20 --mib 2 --output $runName
    if ($LASTEXITCODE -ne 0) { throw 'Smoke campaign failed' }
} finally { Pop-Location }
