# Fresh evaluation results

These are measured local emulator results from this implementation, not the paper's original measurements and not live Kubernetes/CSI results.

Environment: Windows-10-10.0.26200-SP0; Python 3.11.1; 30 trials per condition; 24 MiB; seed 20260919.

| Experiment / condition | Success | Rate |
|---|---:|---:|
| baseline/snapshot | 30/30 | 100% |
| baseline/chunked | 30/30 | 100% |
| ablation/naive | 30/120 | 25% |
| ablation/api | 60/120 | 50% |
| ablation/api-storage | 90/120 | 75% |
| ablation/full | 120/120 | 100% |
| portability/A | 30/30 | 100% |
| portability/B | 30/30 | 100% |
| portability/C | 30/30 | 100% |
| migration/full | 30/30 | 100% |
| fault/partial-data-corruption | 30/30 | 100% |
| fault/api-version-skew | 30/30 | 100% |
| fault/storage-mapping-disabled | 30/30 | 100% |
| fault/dependency-outage | 30/30 | 100% |
| fault/configuration-drift | 30/30 | 100% |

HTTP: 0/1000 errors; p95 8.383 ms.

Raw trials: `trials.jsonl`. Distributions: `summary.csv` and `summary.json`. Environment: `environment.json`.

The workload bytes and outcomes are deterministic; timings, UUIDs, and timestamps are not. Hashing, fsync, graph ordering and HTTP verification add overhead relative to the original paper's unspecified source implementation.
