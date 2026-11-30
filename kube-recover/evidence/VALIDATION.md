# Delivered validation

## Automated tests

The current automated suite passes planner boundary cases, corrupt artifacts, atomic restore, idempotent retry, a reduced experiment, HTTP behavior, Velero orchestration boundaries, and dashboard APIs.

## Full emulator protocol

- 60/60 baseline restores passed all four oracle dimensions.
- Ablation: 30/120 naive; 60/120 API-only; 90/120 API + storage; 120/120 full.
- 90/90 portability plans passed across Profiles A-C.
- 30/30 end-to-end migrations accepted.
- 150/150 injected faults were detected and recovered.
- 0/1,000 HTTP probe errors.

These are fresh Windows-host measurements. The host was shared with Docker and other workloads; performance was not isolated. The original paper source code and raw data were not supplied. See emulator/RESULTS.md and the raw JSONL/CSV for measured timings.

## Live cross-cluster validation

Accepted: **True**. Source: `docker-desktop`. Target: `kind-kr-target-x20`. Cross-cluster: `True`.

Source namespace: `kr-source-961da742`. Target namespace: `kr-target-961da742`.

Oracle dimensions: `{"data": true, "health": true, "resources": true, "service": true}`. HTTP errors: 0/100.

The real test copied actual source PVC bytes through the verified chunked repository, changed StorageClass from hostpath to standard, remapped namespace, and verified target resources, full-state checksum, service behavior and health. It used local Kubernetes v1.36.1 clusters. It was not a Velero/Kopia/CSI or managed-cloud benchmark.

The newly created target required failCgroupV1=false on this older WSL host. That local compatibility setting is documented in deploy/kind-cgroup-v1.yaml. The first bootstrap attempt failed and was automatically removed by Kind; the retry succeeded.

## Remaining boundaries

Real Velero 1.18.2 FSB/Kopia and MinIO provisioning, backup synchronization and cross-cluster restore were performed. The 24 MiB PVC transfer completed in both directions and the independent oracle accepted the target. CSI was not tested. General database consistency, live traffic cutover, arbitrary CRD conversion, production hardening and provider-specific snapshot compatibility remain outside this implementation contract.

The fixture applications and project target cluster are retained for inspection. The existing Docker Desktop and unrelated clusters were not deleted. Use docs/LIVE_KUBERNETES.md to clean up only the exact recorded project resources.

## Archive

The ZIP contains source, tests, deployment files, documentation and text/JSON/CSV evidence. Reproducible binary fixtures and the live local repository are omitted from the ZIP to keep it small; they remain in the delivered project folder and can be regenerated with the CLI. Credentials, kubeconfigs and downloaded tools are excluded.
