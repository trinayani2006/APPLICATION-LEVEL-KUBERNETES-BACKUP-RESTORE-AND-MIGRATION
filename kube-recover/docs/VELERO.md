# Actual Velero backup and migration

## One-command automated run

After Docker Desktop and the two named clusters are available, run this from the project folder. The script downloads and verifies missing Velero/Kind clients, starts the dashboard and MinIO, installs or validates Velero, creates dedicated volumes, loads the image, migrates, verifies, and publishes progress to http://localhost:8090.

```powershell
.\scripts\run-velero-migration.ps1 `
    -Kubeconfig "C:\path\to\kubeconfig-with-both-contexts.yaml"
```

The detailed sections below explain what the automated command performs and how to inspect each component.

The `velero-demo` command creates the read-only 24 MiB sample application in a new source namespace, asks **Velero** to back up its Kubernetes resources and PVC, waits for the backup to synchronize to the target cluster, and asks **Velero** to restore it in a new target namespace. It then checks resources, full-file SHA-256, HTTP record responses, readiness and latency. The target data is never copied by the project's custom repository adapter.

Implementation status: implemented and validated. A real two-cluster run backed up and restored all 25,165,824 bytes, completed both Velero operations, passed resources/data/service/health checks, and served 100 HTTP probes with zero errors. Raw results are under `evidence/velero`.

The browser at port 8090 retains the custom Docker backup controls and adds a separate Velero + MinIO cross-cluster panel. It reads automation evidence through a read-only mount and displays stages, tool calls, transferred bytes and verification. It cannot mutate Kubernetes itself and receives neither a kubeconfig nor the Docker socket.

## Prerequisites

- Docker Desktop with Linux containers; two reachable Kubernetes clusters; Python 3.11+ and kubectl.
- Velero CLI **v1.18.2**, from [official releases](https://github.com/velero-io/velero/releases/tag/v1.18.2). Verify the downloaded archive's SHA-256 against the release digest/checksum before extraction. Put velero.exe on PATH or supply its absolute path to `-Velero`.
- Velero server **v1.18.2** and AWS object-store plugin **v1.14.0** are pinned by the installer. [Official compatibility table](https://github.com/velero-io/velero-plugin-for-aws#compatibility).
- Both clusters must reach the same S3-compatible bucket and use the same repository password. The source location is ReadWrite; the target location is ReadOnly.
- A compatible filesystem PVC StorageClass on each cluster and enough space for a 1 GiB claim. Raw hostPath volumes are not supported by Velero FSB; use supported PVC-backed storage/local volumes. Storage compatibility must be validated in the real run. This is not a CSI snapshot workflow.
- Both clusters need the `kube-recover:0.1.0` image available. The example below uses the existing local clusters; names/paths must be changed on another laptop.

Node agents run on cluster nodes and access kubelet volume paths. The installer adds cluster RBAC, the Velero deployment, CRDs, secrets and the node-agent DaemonSet. It refuses an existing `velero` namespace so it does not overwrite someone else's installation. Inspect partial installations before retrying; it deliberately does not auto-delete them.

## 1. Open the project and select credentials

Run from the folder containing the project's Dockerfile:

```powershell
cd "C:\path\to\kube-recover"
kubectl config get-contexts
```

On the original machine, the combined kubeconfig is at `C:\Users\rohit\Documents\Codex\2026-09-19\this-is-x20\work\test-kubeconfig.yaml`. Set `$env:KUBECONFIG` to that file if your usual kubeconfig does not contain both project contexts. Kubeconfigs and secrets are not included in the shared ZIP.

## 2. Start the local evaluation backup repository

```powershell
.\scripts\start-velero-store.ps1
```

This creates generated credentials under `runs/velero-setup`, starts the separate `kube-recover-velero` Compose project, creates bucket `velero`, and prints its S3 endpoint. It requires both local cluster nodes to be attached to Docker's existing `kind` network. The old MinIO release is pinned for this isolated evaluation only; use a maintained S3 service with TLS and least-privilege credentials for deployment outside the lab.

Open **http://localhost:9091** for MinIO. The username/password are in your local `runs/velero-setup/minio.env`. Do not share this file. Backups persist in `kube-recover-velero_backup-data`. No existing Docker application volume is changed.

## 3. Install Velero on both clusters

Set `$endpoint` to the exact S3 endpoint printed above:

```powershell
$endpoint = "http://REPLACE_WITH_PRINTED_IP:9000"
.\scripts\install-velero.ps1 `
    -SourceContext docker-desktop `
    -TargetContext kind-kr-target-x20 `
    -CredentialsFile runs/velero-setup/credentials `
    -RepositoryPasswordFile runs/velero-setup/repository-password `
    -S3Url $endpoint
```

If the MinIO container is recreated with a different IP, update both BackupStorageLocations' `spec.config.s3Url` to the new printed endpoint. Do not change the repository password after backups have been created.

Verify each installation:

```powershell
kubectl --context docker-desktop -n velero get deployments,daemonsets,pods
kubectl --context kind-kr-target-x20 -n velero get deployments,daemonsets,pods
kubectl --context docker-desktop -n velero get backupstoragelocations
kubectl --context kind-kr-target-x20 -n velero get backupstoragelocations
```

PASS: deployments and node agents are ready; both backup locations are Available; target access mode is ReadOnly.

## 4. Prepare dedicated volumes, build/load the image and migrate

For the existing single-node Kind-backed clusters, prepare one dedicated local PV on each side. Each command prints a new StorageClass; use those values as SOURCE_CLASS and TARGET_CLASS below. Each static PV supports one claim, so repeat this step for a new demo. Existing application volumes are not changed.

```powershell
.\scripts\prepare-velero-local-storage.ps1 -Context docker-desktop -NodeContainer desktop-control-plane
.\scripts\prepare-velero-local-storage.ps1 -Context kind-kr-target-x20 -NodeContainer kr-target-x20-control-plane
```

Then, with Kind on PATH:

```powershell
docker build -t kube-recover:0.1.0 .
kind load docker-image kube-recover:0.1.0 --name desktop
kind load docker-image kube-recover:0.1.0 --name kr-target-x20

python -m kube_recover velero-demo `
    --source-context docker-desktop `
    --target-context kind-kr-target-x20 `
    --source-class SOURCE_CLASS --target-class TARGET_CLASS `
    --output "runs/velero-$(Get-Date -Format 'yyyyMMdd-HHmmss')" `
    --probes 100 --timeout 900
```

The helper creates local filesystem PVs with Retain policy; data remains on the selected node after claim deletion. These volumes are for this single-node lab. On other machines use the actual cluster names and suitable filesystem storage. Every run creates fresh `kr-vsource-*` and `kr-vtarget-*` namespaces. Source data, backups and target namespaces remain available after the run; no destructive cleanup runs automatically.

## 5. Check the real Velero results

```powershell
kubectl --context docker-desktop -n velero get backups,podvolumebackups
kubectl --context kind-kr-target-x20 -n velero get backups,restores,podvolumerestores
kubectl --context kind-kr-target-x20 get pods,pvc -A
```

PASS requires all of the following:

1. Source Backup and target Restore phases are **Completed**, with zero errors.
2. PodVolumeBackup and PodVolumeRestore objects exist and are Completed. A metadata-only backup is rejected.
3. `velero-result.json` contains `accepted: true` and four true `dimensions`.
4. HTTP service errors are zero; the restored checksum and size match the independent source expectations.

The run directory contains raw backup/restore status, per-volume progress, source manifests, hashed plan, expected state and the application oracle result. Unknown byte totals produce a null percentage, not a made-up value. A failed stage writes `accepted: false` plus the error. For diagnosis, inspect `kubectl --context CONTEXT -n velero logs deployment/velero` and the node-agent pod logs.

This supports the sample read-only application. Database quiescing hooks, application-specific transaction consistency, CSI benchmarking and production disaster-recovery guarantees remain outside this adapter.

References: [Velero FSB](https://velero.io/docs/v1.18/file-system-backup/), [cross-cluster migration](https://velero.io/docs/v1.18/migration-case/), [restore modifiers](https://velero.io/docs/v1.18/restore-resource-modifiers/).
