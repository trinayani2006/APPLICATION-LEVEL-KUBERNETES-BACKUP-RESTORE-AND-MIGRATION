param(
    [Parameter(Mandatory=$true)][string]$Kubeconfig,
    [string]$SourceContext = 'docker-desktop',
    [string]$TargetContext = 'kind-kr-target-x20',
    [string]$SourceNode = 'desktop-control-plane',
    [string]$TargetNode = 'kr-target-x20-control-plane',
    [string]$SourceKindCluster = 'desktop',
    [string]$TargetKindCluster = 'kr-target-x20',
    [string]$Kind = 'kind',
    [string]$Velero = 'velero',
    [int]$Probes = 100
)
$ErrorActionPreference = 'Stop'
$project = Split-Path $PSScriptRoot -Parent
Push-Location $project
try {
    $env:KUBECONFIG = (Resolve-Path -LiteralPath $Kubeconfig).Path
    if ($SourceContext -eq $TargetContext) { throw 'Source and target contexts must be different' }
    foreach ($context in @($SourceContext,$TargetContext)) {
        & kubectl --context $context get nodes | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Cannot reach Kubernetes context $context" }
    }

    # Keep the browser UI running while this host process safely owns cluster credentials.
    & docker compose up -d --build
    if ($LASTEXITCODE -ne 0) { throw 'Dashboard startup failed' }
    $storeOutput = & $PSScriptRoot/start-velero-store.ps1
    $endpointLine = $storeOutput | Where-Object { $_ -match '^S3 endpoint .*http://' } | Select-Object -Last 1
    if (-not $endpointLine -or $endpointLine -notmatch '(http://[^ ]+:9000)') { throw 'Cannot determine MinIO endpoint' }
    $endpoint = $Matches[1]

    # Obtain the official CLI if it is not already available.
    if (-not (Get-Command $Velero -ErrorAction SilentlyContinue)) {
        $tools = Join-Path $project 'runs/tools'
        New-Item -ItemType Directory -Force $tools | Out-Null
        $archive = Join-Path $tools 'velero-v1.18.2-windows-amd64.tar.gz'
        $release = Invoke-RestMethod 'https://api.github.com/repos/velero-io/velero/releases/tags/v1.18.2'
        $asset = $release.assets | Where-Object name -eq 'velero-v1.18.2-windows-amd64.tar.gz'
        if (-not $asset -or -not $asset.digest) { throw 'Official Velero release digest is unavailable' }
        Invoke-WebRequest $asset.browser_download_url -OutFile $archive
        $actual = 'sha256:' + (Get-FileHash $archive -Algorithm SHA256).Hash.ToLower()
        if ($actual -ne $asset.digest) { throw 'Velero download checksum mismatch' }
        & tar -xzf $archive -C $tools
        if ($LASTEXITCODE -ne 0) { throw 'Velero extraction failed' }
        $Velero = Join-Path $tools 'velero-v1.18.2-windows-amd64/velero.exe'
    } else { $Velero = (Get-Command $Velero).Source }
    if (-not (Get-Command $Kind -ErrorAction SilentlyContinue)) {
        $tools = Join-Path $project 'runs/tools'
        New-Item -ItemType Directory -Force $tools | Out-Null
        $Kind = Join-Path $tools 'kind.exe'
        $release = Invoke-RestMethod 'https://api.github.com/repos/kubernetes-sigs/kind/releases/tags/v0.33.0'
        $asset = $release.assets | Where-Object name -eq 'kind-windows-amd64'
        if (-not $asset -or -not $asset.digest) { throw 'Official Kind release digest is unavailable' }
        Invoke-WebRequest $asset.browser_download_url -OutFile $Kind
        $actual = 'sha256:' + (Get-FileHash $Kind -Algorithm SHA256).Hash.ToLower()
        if ($actual -ne $asset.digest) { throw 'Kind download checksum mismatch' }
    } else { $Kind = (Get-Command $Kind).Source }

    $sourceInstalled = [bool](& kubectl --context $SourceContext get namespace velero --ignore-not-found -o name)
    $targetInstalled = [bool](& kubectl --context $TargetContext get namespace velero --ignore-not-found -o name)
    if ($sourceInstalled -xor $targetInstalled) { throw 'Only one cluster has Velero. Inspect the partial installation before retrying.' }
    if (-not $sourceInstalled) {
        & $PSScriptRoot/install-velero.ps1 -SourceContext $SourceContext -TargetContext $TargetContext `
            -CredentialsFile runs/velero-setup/credentials -RepositoryPasswordFile runs/velero-setup/repository-password `
            -S3Url $endpoint -Velero $Velero
    } else {
        $credentialFile = (Resolve-Path -LiteralPath 'runs/velero-setup/credentials').Path
        foreach ($pair in @(@($SourceContext,'ReadWrite'),@($TargetContext,'ReadOnly'))) {
            $context,$mode=$pair
            # A ZIP extracted in a new directory creates a new MinIO env file.
            # Keep existing Velero installations authenticated to that store.
            & kubectl --context $context -n velero create secret generic cloud-credentials `
                --from-file="cloud=$credentialFile" --dry-run=client -o json |
                & kubectl --context $context -n velero apply -f -
            if ($LASTEXITCODE -ne 0) { throw "Cannot synchronize MinIO credentials on $context" }
            & kubectl --context $context -n velero rollout restart deployment/velero
            if ($LASTEXITCODE -ne 0) { throw "Cannot restart Velero on $context" }
            $patch = @{spec=@{accessMode=$mode;config=@{region='us-east-1';s3ForcePathStyle='true';s3Url=$endpoint}}} | ConvertTo-Json -Depth 5 -Compress
            # Pass JSON through a file so Windows PowerShell preserves its quotes.
            $patchFile = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N') + '.json')
            try {
                [IO.File]::WriteAllText($patchFile, $patch)
                & kubectl --context $context -n velero patch backupstoragelocation default --type merge --patch-file $patchFile
                if ($LASTEXITCODE -ne 0) { throw "Cannot configure backup location on $context" }
            } finally { Remove-Item -LiteralPath $patchFile -ErrorAction SilentlyContinue }
            & kubectl --context $context -n velero rollout status deployment/velero --timeout=300s
            & kubectl --context $context -n velero rollout status daemonset/node-agent --timeout=300s
            & kubectl --context $context -n velero wait --for=jsonpath='{.status.phase}'=Available backupstoragelocation/default --timeout=180s
            if ($LASTEXITCODE -ne 0) { throw "Velero is not ready on $context" }
        }
    }

    & docker build -t kube-recover:0.1.0 .
    if ($LASTEXITCODE -ne 0) { throw 'Application image build failed' }
    & $Kind load docker-image kube-recover:0.1.0 --name $SourceKindCluster
    if ($LASTEXITCODE -ne 0) { throw 'Cannot load image into source cluster' }
    & $Kind load docker-image kube-recover:0.1.0 --name $TargetKindCluster
    if ($LASTEXITCODE -ne 0) { throw 'Cannot load image into target cluster' }

    $sourceStorage = (& $PSScriptRoot/prepare-velero-local-storage.ps1 -Context $SourceContext -NodeContainer $SourceNode | Select-String 'Use StorageClass: ([^ ]+)').Matches.Groups[1].Value
    $targetStorage = (& $PSScriptRoot/prepare-velero-local-storage.ps1 -Context $TargetContext -NodeContainer $TargetNode | Select-String 'Use StorageClass: ([^ ]+)').Matches.Groups[1].Value
    if (-not $sourceStorage -or -not $targetStorage) { throw 'Dedicated storage setup did not return StorageClass names' }
    $run = 'runs/velero-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
    python -m kube_recover velero-demo --source-context $SourceContext --target-context $TargetContext `
        --source-class $sourceStorage --target-class $targetStorage --image kube-recover:0.1.0 `
        --output $run --probes $Probes --timeout 900
    if ($LASTEXITCODE -ne 0) { throw "Velero migration failed; inspect $run/velero-result.json" }
    $result = Get-Content "$run/velero-result.json" -Raw | ConvertFrom-Json
    if (-not $result.accepted) { throw 'The application oracle rejected the restored target' }
    Write-Host "PASS: automated Velero migration accepted. Evidence: $run"
    Write-Host 'Dashboard: http://localhost:8090 | MinIO: http://localhost:9091'
} finally { Pop-Location }
