# Real Velero + MinIO cross-cluster result

On 2026-09-19 the project completed an actual cross-cluster migration from Kubernetes context `docker-desktop` to `kind-kr-target-x20`.

- Engine: Velero 1.18.2 File System Backup with Kopia
- Object storage: a persistent MinIO bucket shared by both clusters
- Backup: `kr-velero-c43f1f2b2b`, phase Completed
- Restore: `kr-velero-c43f1f2b2b-restore`, phase Completed
- Source namespace: `kr-vsource-c43f1f2b2b`
- Target namespace: `kr-vtarget-c43f1f2b2b`
- PVC backup: 25,165,824 / 25,165,824 bytes (100%)
- PVC restore: 25,165,824 / 25,165,824 bytes (100%)
- Independent acceptance: resources, data, service and health all passed
- Target HTTP probes: 100, errors: 0

The workflow used fresh namespaces and dedicated local PersistentVolumes. It retained the source, target, Velero objects, MinIO backup and evidence after the test. It did not use the project's custom repository for the target data transfer.

The automated entry point is `scripts/run-velero-migration.ps1`. Its output directory is mounted read-only into the dashboard, which visualizes the latest stage, tool calls, byte percentage and acceptance checks. Kubernetes credentials and the Docker socket are not mounted into the dashboard container.
