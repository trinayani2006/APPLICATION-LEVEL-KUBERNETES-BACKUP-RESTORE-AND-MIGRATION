# Kube Recover running and verification guide

Use this guide to start the project, inspect it in Docker Desktop, prove that backup and recovery work, and check the separate Kubernetes source and target clusters. Run PowerShell commands from the project directory unless a step says otherwise.

A green container or a Running pod proves availability only. Accept recovery when the restored data matches the expected state, all verification checks pass, and the application returns correct HTTP responses.

### 1 Open the project

Start Docker Desktop and wait for its engine to be ready. Use Linux containers. Open PowerShell and run the following setup in every new terminal that uses the commands in this guide.

```powershell
$workspace = "C:\Users\rohit\Documents\Codex\2026-09-19\this-is-x20"
$project = Join-Path $workspace "outputs\kube-recover"
Set-Location $project
New-Item -ItemType Directory -Force runs | Out-Null
```

### 2 Start the visible application

```powershell
docker compose up -d --build
docker compose ps
```

Pass when source-app, target-app, and recovery-console all show running with healthy health checks. The target process can be healthy before it has restored data; continue to the dashboard checks on the next page.

| Open in browser | What it shows |
| --- | --- |
| http://localhost:8090 | Recovery console and verification results |
| http://localhost:8091 | Source application and original state |
| http://localhost:8092 | Recovered application and restored state |

### 3 Know which workflow you are testing

The browser console uses three real Docker containers and persistent Docker volumes. It does not call the Kubernetes emulator and does not monitor the Kubernetes pods. Pages 4 and 5 separately verify the retained source and target Kubernetes clusters. The backup repository stores artifacts; it is not a third application cluster.

Current delivered validation: 57 automated tests passed. The Docker workflow completed three accepted operations with 300 HTTP probes and zero errors. These are recorded test results, not a guarantee about a future run.

## Docker Desktop and browser checks

### 4 Check the containers and volumes

In Docker Desktop select Containers and expand kube-recover. Click the published port 8090 beside recovery-console to open the dashboard. In Volumes, check for the three named volumes below.

| Service | Expected state | Persistent volume |
| --- | --- | --- |
| source-app | Running and healthy | kube-recover_source-data |
| target-app | Running and healthy | kube-recover_target-data |
| recovery-console | Running and healthy | kube-recover_recovery-data |

Source and target data, backup artifacts, and run history survive normal container stop/start and recreation. Existing test history may already be visible. The console provides fixed operations for this project and has no Docker socket mount.

### 5 Prove backup and restore

| Action | Required result |
| --- | --- |
| Select Chunked then Run backup and restore | A backup ID appears and the workflow finishes with Recovery verified. |
| Compare source and target | Both show 24.0 MiB and the same complete SHA-256 checksum. |
| Inspect independent verification | Application identity, full data integrity, service behavior, and health and latency all pass. |
| Inspect HTTP errors | 0 / 100 for the latest completed operation. |
| Inspect run history | The latest operation is Verified. Open Latest verification report for raw JSON. |

On a fresh repository the chunked fixture writes 12 MiB of unique payload for 24 MiB of source data. A repeated backup can write zero new payload because of deduplication. Total repository size includes older backups and metadata, so it need not equal 12 MiB.

### 6 Prove that corruption is detected and repaired

After a verified run, click Inject target corruption. This changes one byte in the actual target volume. Pass the detection test only when the console shows Corruption detected, the target checksum differs, and Full data integrity fails. Source data must remain unchanged.

Then click Restore last backup. Pass recovery only when the saved artifact restores the original checksum and all four checks pass again. The application repairs the target from the backup; it does not simply regenerate the fixture. Do not leave the demonstration in the corrupted state.

Optionally repeat with Whole-file copy. It copies the complete 24 MiB state image; this is not a CSI snapshot. All verification checks must still pass.

## PowerShell proof and evidence

### 7 Inspect live health and the completed report

The report endpoint records the last completed run. It can still say accepted after a later corruption. Therefore check current status, checksums, and the report together. Run this after the dashboard operation has finished.

```powershell
$s = Invoke-RestMethod "http://localhost:8090/api/status"
$r = Invoke-RestMethod "http://localhost:8090/api/report"

$ok = (-not $s.busy) -and ($s.phase -eq "accepted") -and `
    $s.source.ready -and $s.target.ready -and `
    $s.target_matches_backup -and `
    ($s.source.sha256 -eq $s.target.sha256) -and `
    $r.accepted -and ($r.service.errors -eq 0)

if (-not $ok) { throw "Recovery acceptance check failed" }
"PASS: current source, target, and saved report agree"
$r.dimensions | Format-List
$r.service | Select-Object count, errors, passed, latency_ms
```

### 8 Save proof of your own run

```powershell
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$r | ConvertTo-Json -Depth 20 |
    Set-Content "runs\docker-report-$stamp.json" -Encoding utf8
docker compose ps --format json |
    Set-Content "runs\docker-containers-$stamp.json" -Encoding utf8
docker compose logs --no-color recovery-console |
    Set-Content "runs\docker-log-$stamp.txt" -Encoding utf8
```

Keep the report, health output, and event log together. Successful reports should contain accepted true, four true dimensions, expected_sha256 equal to observed_sha256, and zero service errors. Logs should show backup verification, restore, and final acceptance.

### 9 Inspect the service endpoints directly

```powershell
Invoke-RestMethod "http://localhost:8091/healthz"
Invoke-RestMethod "http://localhost:8091/state"
Invoke-RestMethod "http://localhost:8092/healthz"
Invoke-RestMethod "http://localhost:8092/state"
Invoke-RestMethod "http://localhost:8092/record?index=0"
```

A healthy response alone does not prove integrity: a readable but corrupted file can remain healthy. Compare the full state checksums and run the corruption/recovery check on page 2. The default application fixture is read-only after initialization.

## Kubernetes nodes pods and storage

### 10 Identify the retained clusters

Docker Desktop shows the cluster node containers. Kubernetes application pods run inside those nodes, so use kubectl for an exact pod and storage inventory. The two clusters below are required to keep the existing cross-cluster demonstration available.

| Resource | Source | Recovery target |
| --- | --- | --- |
| Context | docker-desktop | kind-kr-target-x20 |
| Node | desktop-control-plane | kr-target-x20-control-plane |
| Namespace | kr-source-961da742 | kr-target-961da742 |
| Deployment and Service | state-service | state-service |
| PersistentVolumeClaim | app-data | app-data |

### 11 Load the project contexts and saved namespace names

```powershell
$env:KUBECONFIG = Join-Path $workspace "work\test-kubeconfig.yaml"
$live = Get-Content "evidence\live\live-result.json" -Raw |
    ConvertFrom-Json
kubectl config get-contexts
```

This kubeconfig is on your current machine and is not included in the shared ZIP because it contains credentials. On another machine, follow the live cluster setup in README.md and use that machine's kubeconfig and new live-result.json.

### 12 Check both clusters

```powershell
kubectl --context $live.source_context get nodes
kubectl --context $live.source_context -n $live.source_namespace `
    get deployments,pods,pvc,services

kubectl --context $live.target_context get nodes
kubectl --context $live.target_context -n $live.target_namespace `
    get deployments,pods,pvc,services
```

| Resource | Required result |
| --- | --- |
| Node | Ready |
| Deployment | READY 1/1 and AVAILABLE 1 |
| Application pod | Running with READY 1/1 |
| PVC | Bound |
| Service | state-service exists and exposes port 8080 |

Pod names include changing suffixes; do not hard-code them. Historical restarts do not automatically mean current failure. Compare restart counts over time; increasing counts require logs and event inspection. Never delete kube-system pods just because they are unfamiliar.

## Verify the Kubernetes application

### 13 Reach the actual recovered service

A Running pod and a Bound PVC are necessary but do not prove that application state survived. Run the full target oracle against the retained live plan and independent expected-state file. Python 3.11 or newer is needed for the project CLI.

In terminal A, complete the setup from pages 1 and 4, then keep this port-forward running. It binds only to your machine. Port 18080 is separate from the Docker dashboard ports.

```powershell
kubectl --context $live.target_context -n $live.target_namespace `
    port-forward service/state-service 18080:8080 `
    --address=127.0.0.1
```

In terminal B, repeat the page 1 directory setup and set the project kubeconfig, then execute the checks below. Leave terminal A running until verification completes.

```powershell
$env:KUBECONFIG = Join-Path $workspace "work\test-kubeconfig.yaml"
Invoke-RestMethod "http://127.0.0.1:18080/healthz"
Invoke-RestMethod "http://127.0.0.1:18080/state"

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
python -m kube_recover verify-live `
    --context kind-kr-target-x20 `
    --plan evidence/live/plan.json `
    --expected evidence/live/expected-state.json `
    --url http://127.0.0.1:18080 `
    --probes 100 `
    --output "runs/kubernetes-check-$stamp.json"
if ($LASTEXITCODE -ne 0) { throw "Kubernetes verification failed" }
```

Pass when the command returns exit code 0, accepted is true, and resources, data, service, and health are all true. Service errors must be zero. Stop the port-forward with Ctrl+C after the test; this does not stop the application.

### 14 Repeat an end to end live migration when needed

This creates new source and target test namespaces. It is not necessary for routine health checking. Both clusters must already contain the kube-recover:0.1.0 application image.

```powershell
python -m kube_recover live-demo `
    --source-context docker-desktop `
    --target-context kind-kr-target-x20 `
    --source-class hostpath --target-class standard `
    --output "runs/live-$(Get-Date -Format 'yyyyMMdd-HHmmss')" `
    --probes 100
```

Use that new run's plan.json, expected-state.json and live-result.json when verifying the new namespaces. This adapter transfers real PVC data through the verified local repository. It does not benchmark real Velero, Kopia or CSI snapshots.

## Restart testing and troubleshooting

### 15 Test persistence without deleting volumes

```powershell
docker compose restart recovery-console
docker compose ps
```

Wait for healthy, reopen http://localhost:8090, and confirm that backup IDs, run history and the target checksum are retained. Then repeat the page 3 current-status acceptance check. The delivered console recreation test retained both backup identity and history.

### 16 Stop and start the project

```powershell
# Stop containers while keeping data
docker compose stop

# Restart the existing containers
docker compose start

# Optional removal of project containers and network only
docker compose down

# Recreate using the existing persistent volumes
docker compose up -d
```

Do not add --volumes to docker compose down unless you intend to erase source data, restored data, backups and history. Do not run broad Docker system-prune or volume-prune commands for this project.

### 17 Run the automated checks

```powershell
python --version
python -m unittest discover -s tests -v
```

Expected: Python 3.11 or newer, 57 tests executed, and OK. These tests verify code behavior; repeat the live checks to prove that the running deployment is healthy.

| Symptom | What to inspect or do |
| --- | --- |
| Dashboard unavailable | Check Docker Desktop, docker compose ps, port 8090, and console logs. |
| Target awaiting data | Run backup and restore. An empty target is expected on first startup. |
| Checksum mismatch | Restore last backup; repeat all acceptance checks. Do not accept a stale report. |
| Pod Pending or PVC Pending | Inspect pod events, scheduling capacity and the StorageClass provisioner. |
| CrashLoopBackOff or rising restarts | Inspect application logs, previous container logs and pod events. |
| ImagePullBackOff | Load the exact image tag into the node or use a reachable registry. |

## Cleanup record and final acceptance

### 18 Cleanup completed on this machine

The two older clusters below were inspected and removed at the user's request. Each contained only default/system namespaces and system workloads, with no application workloads, PVCs, PVs or CRDs. The default namespace contained only the Kubernetes service and root CA ConfigMap.

| Cluster | Action | Reason |
| --- | --- | --- |
| kc-source | Deleted | Empty older Kind cluster; not used by this project. |
| kc-target | Deleted | Empty older Kind cluster; not used by this project. |
| desktop | Retained | Docker Desktop Kubernetes source cluster. |
| kr-target-x20 | Retained | Kubernetes recovery target with application and PVC. |

Deleting the two unused clusters removed their system pods and node containers. No extra project helper pods remained to delete. The source and target application pods, their PVCs, the three Docker services and all three Docker volumes were retained. Docker Desktop support containers and the unrelated dmfes-broker were left intact.

### 19 Inspect the remaining inventory

```powershell
& (Join-Path $workspace "work/tools/kind.exe") get clusters
docker ps --format "{{.Names}} | {{.Status}}"
docker compose ps
```

Expected Kind cluster names: desktop and kr-target-x20. Do not delete kr-target-x20 if you want to keep the existing Kubernetes target application. A backup repository is storage, not an additional cluster that should be deleted.

### 20 Final acceptance checklist

| Check | Pass condition |
| --- | --- |
| Docker services | All three services running and healthy. |
| Docker recovery | Current checksums agree, four checks pass, and HTTP errors are zero. |
| Fault response | Corruption causes a detected failure; saved-backup restore repairs it. |
| Persistence | Backup identity and history remain after console restart/recreation. |
| Kubernetes infrastructure | Both nodes Ready, application pods 1/1, and both PVCs Bound. |
| Kubernetes application | Full verify-live oracle accepts resources, data, service and health. |

Post-cleanup verification passed: three Docker services were healthy; both Kubernetes application sides had Ready nodes, ready pods and Bound claims; source and target HTTP data matched the independent expected checksum. No claim is made here about managed-cloud performance or unexecuted Velero/CSI integrations.

Audit files: evidence/cleanup/cleanup.json and evidence/cleanup/post-cleanup-verification.json. Earlier Docker evidence is in evidence/docker-desktop, and the full Kubernetes test evidence is in evidence/live. Read README.md for deployment details and implementation scope.
