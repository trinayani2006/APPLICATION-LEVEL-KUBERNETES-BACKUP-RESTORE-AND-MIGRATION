$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    $root = Join-Path $PWD 'runs/velero-setup'
    New-Item -ItemType Directory -Force $root | Out-Null
    $envFile = Join-Path $root 'minio.env'
    if (-not (Test-Path -LiteralPath $envFile)) {
        $password = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
        $repositoryPassword = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
        [IO.File]::WriteAllText($envFile, "MINIO_ROOT_USER=kuberecover`nMINIO_ROOT_PASSWORD=$password`n")
        [IO.File]::WriteAllText((Join-Path $root 'credentials'), "[default]`naws_access_key_id=kuberecover`naws_secret_access_key=$password`n")
        [IO.File]::WriteAllText((Join-Path $root 'repository-password'), $repositoryPassword)
    }
    if (-not (Test-Path "$root/credentials") -or -not (Test-Path "$root/repository-password")) {
        throw 'Credential files are missing; recover the original files instead of rotating an existing repository password'
    }
    & docker compose --env-file $envFile -f deploy/velero/compose.yaml up -d
    if ($LASTEXITCODE -ne 0) { throw 'MinIO startup failed' }
    $initId = & docker compose --env-file $envFile -f deploy/velero/compose.yaml ps -a -q bucket-init
    $result = & docker wait $initId
    if ($LASTEXITCODE -ne 0 -or $result -ne '0') { throw 'Bucket initialization failed; inspect bucket-init logs' }
    $storeId = & docker compose --env-file $envFile -f deploy/velero/compose.yaml ps -q minio
    # Parse the network map as JSON. Accessing `.Networks.kind` directly is
    # ambiguous to newer Docker template parsers because `kind` is a function.
    $networksJson = & docker inspect $storeId --format '{{json .NetworkSettings.Networks}}'
    $networks = $networksJson | ConvertFrom-Json
    $address = $networks.kind.IPAddress
    if ($LASTEXITCODE -ne 0 -or -not $address) { throw 'Cannot find MinIO on the Kind network' }
    # The orchestrator captures this success-stream line and extracts the URL.
    Write-Host "S3 endpoint for both Kind clusters: http://${address}:9000"
    Write-Output "S3 endpoint for both Kind clusters: http://${address}:9000"
    Write-Host 'MinIO console: http://localhost:9091 (credentials in runs/velero-setup/minio.env)'
} finally { Pop-Location }
