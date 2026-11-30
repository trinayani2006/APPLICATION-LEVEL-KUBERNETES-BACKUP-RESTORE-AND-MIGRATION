param(
    [Parameter(Mandatory=$true)][string]$Context,
    [Parameter(Mandatory=$true)][string]$NodeContainer
)
$ErrorActionPreference='Stop'
$nodes = & kubectl --context $Context get nodes -o json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or $nodes.items.Count -ne 1) { throw 'This local lab helper requires a single-node Kind cluster' }
$node = $nodes.items[0].metadata.name
if ($node -ne $NodeContainer) { throw 'Node container must match the selected cluster node' }
$suffix = [guid]::NewGuid().ToString('N').Substring(0,10)
$storageClass = 'kr-velero-' + $suffix
$path = '/var/local/' + $storageClass
# New dedicated directory only, inside the explicitly selected Kind node.
& docker exec $NodeContainer mkdir -p $path
if ($LASTEXITCODE -ne 0) { throw 'Cannot create node directory' }
& docker exec $NodeContainer chown 10001:10001 $path
if ($LASTEXITCODE -ne 0) { throw 'Cannot set sample application ownership' }
$objects = @(
    @{apiVersion='storage.k8s.io/v1';kind='StorageClass';metadata=@{name=$storageClass};provisioner='kubernetes.io/no-provisioner';volumeBindingMode='WaitForFirstConsumer'},
    @{apiVersion='v1';kind='PersistentVolume';metadata=@{name=$storageClass;labels=@{'app.kubernetes.io/managed-by'='kube-recover'}};spec=@{
        capacity=@{storage='1Gi'};volumeMode='Filesystem';accessModes=@('ReadWriteOnce');persistentVolumeReclaimPolicy='Retain';storageClassName=$storageClass;
        local=@{path=$path};nodeAffinity=@{required=@{nodeSelectorTerms=@(@{matchExpressions=@(@{key='kubernetes.io/hostname';operator='In';values=@($node)})})}}
    }}
)
@{apiVersion='v1';kind='List';items=$objects} | ConvertTo-Json -Depth 20 | & kubectl --context $Context apply -f -
if ($LASTEXITCODE -ne 0) { throw 'Local volume setup failed' }
# Emit on the success stream so the orchestration script can capture the name.
Write-Output "Use StorageClass: $storageClass (one dedicated claim; rerun helper for each new demo)"
