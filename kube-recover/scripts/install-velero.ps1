param(
    [Parameter(Mandatory=$true)][string]$SourceContext,
    [Parameter(Mandatory=$true)][string]$TargetContext,
    [Parameter(Mandatory=$true)][string]$CredentialsFile,
    [Parameter(Mandatory=$true)][string]$RepositoryPasswordFile,
    [string]$S3Url = 'http://kr-velero-minio:9000',
    [string]$Bucket = 'velero',
    [string]$Velero = 'velero'
)
$ErrorActionPreference = 'Stop'
if ($SourceContext -eq $TargetContext) { throw 'Use two distinct cluster contexts' }
foreach ($context in @($SourceContext, $TargetContext)) {
    $existing = & kubectl --context $context get namespace velero --ignore-not-found -o name
    if ($LASTEXITCODE -ne 0) { throw "Cannot access $context" }
    if ($existing) { throw "Velero namespace already exists on $context; inspect it instead of overwriting an installation" }
}
$CredentialsFile = (Resolve-Path -LiteralPath $CredentialsFile).Path
$RepositoryPasswordFile = (Resolve-Path -LiteralPath $RepositoryPasswordFile).Path
foreach ($context in @($SourceContext, $TargetContext)) {
    & kubectl --context $context create namespace velero
    if ($LASTEXITCODE -ne 0) { throw 'Namespace creation failed' }
    # Same repository password on both clusters; set before the first backup.
    & kubectl --context $context -n velero create secret generic velero-repo-credentials "--from-file=repository-password=$RepositoryPasswordFile"
    if ($LASTEXITCODE -ne 0) { throw 'Repository secret creation failed' }
    $mode = if ($context -eq $TargetContext) { 'ReadOnly' } else { 'ReadWrite' }
    & $Velero --kubecontext $context install --provider aws `
        --image velero/velero:v1.18.2 --plugins velero/velero-plugin-for-aws:v1.14.0 `
        --bucket $Bucket --secret-file $CredentialsFile --use-node-agent `
        --use-volume-snapshots=false `
        --backup-location-config "region=us-east-1,s3ForcePathStyle=true,s3Url=$S3Url"
    if ($LASTEXITCODE -ne 0) { throw "Velero installation failed on $context" }
    # Windows Velero CLI uses OS path separators for Linux host paths.
    $agent = & kubectl --context $context -n velero get daemonset node-agent -o json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect node-agent paths' }
    $ops = @()
    for ($i=0; $i -lt $agent.spec.template.spec.volumes.Count; $i++) {
        $volume = $agent.spec.template.spec.volumes[$i]
        if ($volume.hostPath -and $volume.hostPath.path.Contains('\')) {
            $ops += @{op='replace';path="/spec/template/spec/volumes/$i/hostPath/path";value=$volume.hostPath.path.Replace('\','/')}
        }
    }
    if ($ops.Count) {
        $fixFile = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N') + '.json')
        try {
            [IO.File]::WriteAllText($fixFile, (ConvertTo-Json -InputObject @($ops) -Depth 10))
            & kubectl --context $context -n velero patch daemonset node-agent --type json --patch-file $fixFile
            if ($LASTEXITCODE -ne 0) { throw 'Cannot normalize Linux node-agent paths' }
        } finally { Remove-Item -LiteralPath $fixFile -ErrorAction SilentlyContinue }
    }
    $patchFile = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N') + '.json')
    try {
        [IO.File]::WriteAllText($patchFile, ('{"spec":{"accessMode":"' + $mode + '"}}'))
        & kubectl --context $context -n velero patch backupstoragelocation default --type merge --patch-file $patchFile
        if ($LASTEXITCODE -ne 0) { throw 'Backup location access mode update failed' }
    } finally { Remove-Item -LiteralPath $patchFile -ErrorAction SilentlyContinue }
    & kubectl --context $context -n velero rollout status deployment/velero --timeout=300s
    if ($LASTEXITCODE -ne 0) { throw 'Velero server is not ready' }
    & kubectl --context $context -n velero rollout status daemonset/node-agent --timeout=300s
    if ($LASTEXITCODE -ne 0) { throw 'Node agent is not ready' }
}

