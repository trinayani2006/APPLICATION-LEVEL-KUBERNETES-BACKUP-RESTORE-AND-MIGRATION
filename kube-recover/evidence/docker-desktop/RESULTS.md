# Docker Desktop validation

57 current automated tests passed. Browser-driven chunked backup/restore, real target-volume corruption, recovery from the saved backup, and whole-file backup/restore all passed. Three verified operations served 300 HTTP probes with zero errors. Recreating the console preserved backup identity, run history and successful target checks.

Three containers run in the kube-recover Compose project. Console: http://localhost:8090. Source: http://localhost:8091. Target: http://localhost:8092.

This Docker workflow is separate from the independently validated Velero/MinIO cross-cluster workflow recorded under evidence/velero. No Docker socket or host kubeconfig is mounted into the dashboard.
