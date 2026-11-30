"""Executable measurements. No paper result is inserted as a measured value."""
from __future__ import annotations

import copy
import csv
import json
import os
from pathlib import Path
import platform
import shutil
import tempfile
import time
import tracemalloc

from .emulator import Cluster, expected_state, migrate, oracle
from .fixtures import SEED, challenge, fixture, rules, target_profile, workload
from .planner import plan, validate_plan
from .repository import Repository
from .service import RunningService, probe
from .util import RecoveryError, digest, distribution, read_json, write_json


def evaluate(output, trials=30, probes=1000, mib=24):
    if trials < 1 or probes < 1:
        raise RecoveryError("Trials and probes must be positive")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    if (output / "summary.json").exists() or (output / "trials.jsonl").exists():
        raise RecoveryError("Use a fresh output directory to preserve previous evidence")
    rows = []
    def record(**row):
        rows.append(row)
        with (output / "trials.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    envelope = {"implementation": "kube-recover 0.1.0", "mode": "local-emulator", "seed": SEED,
                "fixture_mib": mib, "trials_per_condition": trials, "probes": probes,
                "platform": platform.platform(), "python": platform.python_version(), "logical_cpus": os.cpu_count(),
                "timestamp_unix": time.time(), "percentile_method": "nearest-rank",
                "timing_notes": "perf_counter wall time, fsync enabled; Python tracemalloc active for baseline backup/restore; excludes OS page cache",
                "memory_limit": "not constrained", "live_kubernetes": False}
    write_json(output / "environment.json", envelope)
    print("Running baseline backup/restore trials...", flush=True)
    with tempfile.TemporaryDirectory(prefix="kube-recover-evaluation-") as tmp:
        root = Path(tmp)
        state = fixture(root / "source" / "state.bin", mib)
        expected = expected_state(state)
        write_json(output / "expected-state.json", expected)
        target = target_profile()
        mapping = rules()
        resources = workload()
        good_plan = plan(resources, target, mapping)
        validate_plan(good_plan)
        write_json(output / "example-plan.json", good_plan)
        for method in ("snapshot", "chunked"):
            for trial in range(trials):
                with tempfile.TemporaryDirectory(dir=root) as trial_dir:
                    repo = Repository(Path(trial_dir) / "repository")
                    cluster = Cluster(Path(trial_dir) / "target", target)
                    tracemalloc.start()
                    b = repo.backup(state, resources, method)
                    r = repo.restore(b["backup_id"], cluster.state)
                    _, peak = tracemalloc.get_traced_memory()
                    tracemalloc.stop()
                    cluster.apply(good_plan)
                    verification = oracle(cluster, good_plan, expected)
                    record(experiment="baseline", condition=method, trial=trial, **{**b, **r},
                           peak_python_bytes=peak, oracle=verification, accepted=verification["accepted"])
        print("Running compatibility ablation and profile sensitivity...", flush=True)
        for variant in ("naive", "api", "api-storage", "full"):
            for condition in ("compatible", "api", "storage", "namespace-crd"):
                for trial in range(trials):
                    rs, tp = challenge(condition)
                    start = time.perf_counter()
                    p = plan(rs, tp, mapping, variant)
                    elapsed = (time.perf_counter() - start) * 1000
                    admitted = False
                    if p["accepted"]:
                        c = Cluster(root / "ablation-target", tp)
                        c.apply(p)
                        admitted = digest(c.resources()) == p["config_hash"]
                    record(experiment="ablation", condition=variant, challenge=condition, trial=trial,
                           planning_ms=elapsed, transformations=len(p["transformations"]), accepted=admitted,
                           rejections=p["rejections"], config_hash=p["config_hash"])
        for name in "ABC":
            for trial in range(trials):
                tp, rm = target_profile(name), rules(name)
                start = time.perf_counter()
                p = plan(resources, tp, rm)
                elapsed = (time.perf_counter() - start) * 1000
                validate_plan(p)
                record(experiment="portability", condition=name, trial=trial, planning_ms=elapsed,
                       accepted=p["accepted"], target_hash=p["target_hash"], rules_hash=p["rules_hash"],
                       transformations=len(p["transformations"]))
        repo = Repository(root / "durable-repository")
        backup = repo.backup(state, resources)
        backup_id = backup["backup_id"]
        cluster = Cluster(root / "recovered", target)
        print("Running end-to-end migrations...", flush=True)
        for trial in range(trials):
            result = migrate(repo, backup_id, cluster, mapping, expected)
            record(experiment="migration", condition="full", trial=trial, accepted=result["accepted"],
                   oracle=result["dimensions"], end_to_end_ms=result["end_to_end_ms"])
        print("Injecting five fault classes and verifying recovery...", flush=True)
        for fault in ("partial-data-corruption", "api-version-skew", "storage-mapping-disabled", "dependency-outage", "configuration-drift"):
            for trial in range(trials):
                # Begin from a known-good checkpoint, then actually break a component.
                repo.restore(backup_id, cluster.state)
                cluster.apply(good_plan)
                trace = ["injected"]
                offline = None
                detected = False
                if fault == "partial-data-corruption":
                    with cluster.state.open("r+b") as f:
                        f.seek(4096)
                        f.write(b"CORRUPT")
                    detected = not oracle(cluster, good_plan, expected)["accepted"]
                elif fault == "api-version-skew":
                    bad_rules = copy.deepcopy(mapping)
                    bad_rules["deployment_to_apps_v1"] = False
                    detected = not plan(resources, target, bad_rules)["accepted"]
                elif fault == "storage-mapping-disabled":
                    bad_rules = copy.deepcopy(mapping)
                    bad_rules["storage_map"] = {}
                    detected = not plan(resources, target, bad_rules)["accepted"]
                elif fault == "dependency-outage":
                    path = repo._backup_path(backup_id)
                    offline = path.with_suffix(".offline")
                    path.rename(offline)
                    try:
                        repo.manifest(backup_id)
                    except FileNotFoundError:
                        detected = True
                else:
                    changed = cluster.resources()
                    next(r for r in changed if r["kind"] == "ConfigMap")["data"]["APP_MODE"] = "drifted"
                    write_json(cluster.resources_path, changed)
                    detected = not oracle(cluster, good_plan, expected)["accepted"]
                start = time.perf_counter()
                trace += ["detected" if detected else "NOT_DETECTED", "safe-state"]
                retries = 0
                try:
                    if fault == "dependency-outage":
                        for attempt in range(3):
                            try:
                                repo.manifest(backup_id)
                                break
                            except FileNotFoundError:
                                retries += 1
                                time.sleep(0.005 * (attempt + 1))
                                if attempt == 1:
                                    offline.rename(path)
                        else:
                            raise RecoveryError("Bounded repository retry exhausted")
                    if fault in {"partial-data-corruption", "dependency-outage"}:
                        repo.restore(backup_id, cluster.state)
                    recovered_plan = plan(resources, target, mapping)
                    cluster.apply(recovered_plan)
                    trace.append("reconciled")
                    verification = oracle(cluster, recovered_plan, expected)
                finally:
                    if offline is not None and offline.exists():
                        offline.rename(path)
                elapsed = (time.perf_counter() - start) * 1000
                trace.append("verified" if verification["accepted"] else "rejected")
                record(experiment="fault", condition=fault, trial=trial, detected=detected,
                       accepted=detected and verification["accepted"], recovery_ms=elapsed,
                       retries=retries, trace=trace, oracle=verification)
        print(f"Running {probes} real loopback HTTP probes...", flush=True)
        with RunningService(cluster.state) as app:
            service = probe(app.url, expected["record0_hash"], probes)
        write_json(output / "http-probes.json", service)
    groups = {}
    for row in rows:
        key = row["experiment"] + "/" + row["condition"]
        groups.setdefault(key, []).append(row)
    summary = {"environment": envelope, "groups": {}, "service": {k: v for k, v in service.items() if k != "raw_latency_ms"}}
    for key, values in groups.items():
        group = {"trials": len(values), "successful": sum(r["accepted"] for r in values),
                 "success_rate": sum(r["accepted"] for r in values) / len(values)}
        for metric in ("backup_ms", "restore_ms", "planning_ms", "recovery_ms", "end_to_end_ms", "bytes_written", "peak_python_bytes"):
            if metric in values[0]:
                group[metric] = distribution([r[metric] for r in values])
        summary["groups"][key] = group
    baseline = [r for r in rows if r["experiment"] == "baseline"]
    migrations = [r for r in rows if r["experiment"] == "migration"]
    faults = [r for r in rows if r["experiment"] == "fault"]
    summary["kpis"] = {"restore_fidelity": sum(r["accepted"] for r in baseline) / len(baseline),
                       "migration_correctness": sum(r["accepted"] for r in migrations) / len(migrations),
                       "fault_scenario_coverage": len({r["condition"] for r in faults if r["detected"]}) / 5,
                       "recovery_success": sum(r["accepted"] for r in faults) / len(faults),
                       "service_error_rate": service["error_rate"], "request_p95_ms": service["latency_ms"]["p95"]}
    # Ablation rejection is expected and must not mark the whole campaign failed.
    summary["passed"] = (all(r["accepted"] for r in rows if r["experiment"] != "ablation" or r["condition"] == "full") and service["passed"])
    write_json(output / "summary.json", summary)
    with (output / "summary.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["experiment", "condition", "successful", "trials", "success_rate", "metric", "p50", "p95", "p99"])
        for key, value in summary["groups"].items():
            for metric, stats in value.items():
                if isinstance(stats, dict):
                    writer.writerow([*key.split("/"), value["successful"], value["trials"], value["success_rate"], metric, stats["p50"], stats["p95"], stats["p99"]])
    lines = ["# Fresh evaluation results", "", "These are measured local emulator results from this implementation, not the paper's original measurements and not live Kubernetes/CSI results.", "",
             f"Environment: {envelope['platform']}; Python {envelope['python']}; {trials} trials per condition; {mib} MiB; seed {SEED}.", "",
             "| Experiment / condition | Success | Rate |", "|---|---:|---:|"]
    for key, value in summary["groups"].items():
        lines.append(f"| {key} | {value['successful']}/{value['trials']} | {value['success_rate']:.0%} |")
    lines += ["", f"HTTP: {service['errors']}/{probes} errors; p95 {service['latency_ms']['p95']:.3f} ms.", "",
              "Raw trials: `trials.jsonl`. Distributions: `summary.csv` and `summary.json`. Environment: `environment.json`.", "",
              "The workload bytes and outcomes are deterministic; timings, UUIDs, and timestamps are not. Hashing, fsync, graph ordering and HTTP verification add overhead relative to the original paper's unspecified source implementation."]
    (output / "RESULTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary
