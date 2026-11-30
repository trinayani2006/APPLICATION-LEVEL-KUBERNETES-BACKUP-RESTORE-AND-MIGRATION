# Kube Recover

Runnable implementation of **Compatibility-Aware Application-Level Kubernetes Backup, Restore, and Cross-Cluster Migration for Stateful Disaster Recovery**, based on the supplied conference-ready paper.

The research implementation includes deterministic target analysis, declared manifest transformations, dependency ordering, two backup baselines, four-dimensional verification, fault injection, ablation, three-profile portability, and retained raw evidence. A separate live adapter migrates the read-only fixture through actual Kubernetes PVCs. Velero integration bundles are available for supported namespace/PVC mappings.

## Delivered validation

The automated test suite passes, including the Docker console, live migration, Velero orchestration and dashboard API tests. The full emulator campaign passed. A custom-repository PVC migration and a separate real Velero/Kopia/MinIO cross-cluster migration both passed all four oracle dimensions with 0/100 HTTP errors. See [the validation record](evidence/VALIDATION.md) and [the real Velero result](evidence/velero/RESULTS.md). CSI benchmarking remains unverified.

## Docker Desktop with a browser console

The dashboard now shows the source-to-backup-to-target data path, six migration stages with timestamps, and actual restore bytes/percentage. The percentage measures writes to a temporary target file; 100% copied is separate from successful integrity checking, atomic publication, and application verification. Small local transfers can finish between refreshes. Saved-backup restores skip source inspection and backup creation. Failed/interrupted operations and later corruption are explicitly indicated.

After updating the project, run `docker compose up -d --build` and refresh http://localhost:8090. This panel reports the Docker workflow; Kubernetes migration remains a separate CLI operation. The update passed 49 automated tests and a local file/HTTP browser roundtrip. Docker-container validation of this update requires starting Docker Desktop, whose engine was stopped during this check.

See the [running commands and verification guide](docs/RUN_AND_VERIFY.md) for PowerShell commands, expected results, Docker Desktop checks, Kubernetes checks, and the completed cleanup record.

```console
docker compose up -d --build
```

Open **http://localhost:8090**. In Docker Desktop, expand **kube-recover** to see `source-app`, `target-app`, and `recovery-console`. Use the dashboard to run backup/restore, inject a real target-volume corruption, and recover from the saved backup. State and run history persist in named Docker volumes. This workflow uses real containers and volumes, independently of the emulator.

See [Docker Desktop instructions](docs/DOCKER_DESKTOP.md) for the complete walkthrough, commands and scope. The Docker-mode check is application identity, not Kubernetes resource compatibility; use the separate live Kubernetes adapter for that validation.

## Python CLI / research experiments

Requires Python 3.11 or newer. The emulator has **no third-party dependencies**, works on Windows and Linux, and needs neither Docker nor Kubernetes. Run these commands from this project folder:

```console
python -m kube_recover demo --output runs/demo
python -m unittest discover -s tests -v
python -m kube_recover evaluate --output runs/evaluation --trials 30 --probes 1000
```

The demo creates source state, backs it up, plans a migration, restores into a separate target directory, starts a real HTTP service, and checks resources, full-file integrity, a block lookup, and health. Its JSON output must contain `accepted: true` and four true dimensions.

The evaluation emits `RESULTS.md`, `summary.json`, `summary.csv`, `trials.jsonl`, `http-probes.json`, environment metadata, and an example migration plan. Use a fresh output directory for each campaign. Timings are measured on your machine; the paper's published latency numbers are not embedded as results.

To install a shell entry point (optional):

```console
python -m pip install -e .
kube-recover --help
```

JSON manifests work without dependencies. Install `python -m pip install -e ".[yaml]"` for multi-document YAML inputs.

## What is implemented

| Paper component | Implementation | Entry point |
|---|---|---|
| TargetProfile | API/kind/scope catalog, namespace policy, CRDs, storage policy | `discover`, `examples/target-*.json` |
| Compatibility engine | Deployment conversion, PVC mapping, namespace remapping, CRD installation | `plan` |
| Ordering and audit | Dependency graph, cycle checks, stable phase priority, transformation log, hashes | `planner.py` |
| Snapshot-like baseline | Verified whole-state copy | `backup --method snapshot` |
| Chunked file-system baseline | SHA-256, 1 MiB blocks, deduplication | `backup --method chunked` |
| Application oracle | Resources, SHA-256/size, HTTP block lookup, health/SLO | `migrate`, `verify-live` |
| Five faults | Data corruption, API skew, missing storage map, repository outage, drift | `evaluate` |
| Four ablations | Naive / API / API + storage / full | `evaluate` |
| Three-profile sensitivity | Storage modes, class names, namespaces, CRD availability | `evaluate` |
| Real cluster integration | API discovery, source PVC export, target restore, HTTP verification | `live-demo` |
| Velero integration | FSB/CSI Backup spec and restore modifiers from supported plans | `velero-bundle` |

## Individual workflow

```console
python -m kube_recover init --output runs/input
python -m kube_recover plan --resources runs/input/source.json --target runs/input/target-A.json --rules runs/input/rules-A.json --output runs/plan.json
python -m kube_recover backup --repo runs/repository --state runs/input/state.bin --resources runs/input/source.json --method chunked
```

Copy the `backup_id` printed by the backup command:

```console
python -m kube_recover verify-backup --repo runs/repository --backup-id BACKUP_ID
python -m kube_recover restore --repo runs/repository --backup-id BACKUP_ID --output runs/restored.bin
python -m kube_recover migrate --repo runs/repository --backup-id BACKUP_ID --target runs/input/target-A.json --rules runs/input/rules-A.json --expected runs/input/expected-state.json --output runs/target
python -m kube_recover serve --state runs/target/state.bin --port 8080
```

Open `http://127.0.0.1:8080/healthz`, `/state`, or `/record?index=0`. The service reads restored persistent bytes. It does not synthesize a successful checksum.

Commands return 0 on success, 2 on rejected plans/validation errors, and 130 on interruption. Plan rejections are saved to the requested output file. A plan with any rejection cannot execute. Repeating emulator migration reconciles from the verified backup and durable checkpoint.

## Live Kubernetes

**Actual Velero integration:** see [Velero setup and verification](docs/VELERO.md). `scripts/run-velero-migration.ps1` is the one-command entry point after the two clusters exist. It starts MinIO and the dashboard, verifies or installs Velero and its node agents, prepares isolated local volumes, builds and loads the application image, runs FSB/Kopia backup and cross-cluster restore, and executes the independent oracle. The dashboard displays its live stages and byte progress. A real 24 MiB run completed successfully. The dashboard's original button remains a separate Docker-volume recovery workflow.

See [the cluster runbook](docs/LIVE_KUBERNETES.md) for image loading, two-cluster setup, storage policy and verification, and [the Velero runbook](docs/VELERO.md) for the separate FSB/CSI path. All cluster commands require explicit contexts. The live fixture adapter creates fresh namespaces and does not overwrite existing applications.

```console
docker build -t kube-recover:0.1.0 .
python -m kube_recover live-demo --source-context kind-kr-source --target-context kind-kr-target --source-class standard --target-class standard --output runs/live
```

The image must be available on both clusters first. `live-demo` is a real, read-only fixture transfer through PVCs and the local verified repository. It is not a Velero benchmark, CSI snapshot, arbitrary database migration, or zero-downtime cutover.

## Research evidence and scope

Fresh delivered results are under [evidence/emulator](evidence/emulator/RESULTS.md). The protocol uses a 24 MiB image, seed 20260919, 1 MiB chunks, 30 trials per condition, 480 ablation trials, 150 fault trials, 90 portability trials, 30 end-to-end migrations, and 1,000 HTTP probes.

The paper did not supply its original code or raw trial files. This project reconstructs the specified mechanism and fixture design; it does not claim byte-for-byte equivalence with the original implementation. SHA-256, fsync, graph validation, durable checkpoints, Windows filesystem behavior, and real HTTP verification change timings. The benchmark envelope is recorded rather than represented as the paper's Linux 5-CPU environment.

See [architecture and limitations](docs/ARCHITECTURE.md), [paper-to-code traceability](docs/TRACEABILITY.md), and [security/operations](docs/OPERATIONS.md). In particular, storage class policy is a compatibility bound, not a claim about free provider capacity; hashes detect accidental changes, not hostile tampering; the local repository is unencrypted and single-writer; custom-resource schema conversion and provider-specific CSI portability require separate adapters.

## Project layout

```text
kube_recover/     planner, repository, emulator, service, experiments, live/Velero adapters, CLI
examples/         source manifests and three versioned target/rule profiles
deploy/           Kind, workload, storage-policy and Velero integration examples
scripts/          repeatable local-cluster commands
tests/            unit, negative, integration and reduced-campaign tests
docs/             architecture, traceability, operations and live runbooks
evidence/         newly executed validation results, no credentials

## macOS Setup

1. Open Terminal and navigate to the kube-recover project directory.
2. Ensure Python 3.11 or newer is installed using `python3 --version`.
3. Start Docker Desktop before running container-based workflows.
4. Run the following commands:

```bash
python3 -m kube_recover demo --output runs/demo
python3 -m unittest discover -s tests -v
docker compose up -d --build
```

Open http://localhost:8090 to access the recovery dashboard.
```
