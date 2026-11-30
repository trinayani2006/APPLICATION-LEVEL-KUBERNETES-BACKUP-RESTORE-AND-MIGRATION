"""Persistent two-cluster emulator and independent four-dimensional oracle."""
from __future__ import annotations

import hashlib
from pathlib import Path
import time

from .planner import plan, validate_plan
from .repository import Repository
from .service import RunningService, get_json
from .util import RecoveryError, digest, file_hash, read_json, write_json


def expected_state(path):
    with open(path, "rb") as f:
        first = f.read(4096)
    return {"sha256": file_hash(path), "bytes": Path(path).stat().st_size,
            "record0_hash": hashlib.sha256(first).hexdigest()}


class Cluster:
    def __init__(self, root, profile):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.profile = profile
        self.state = self.root / "state.bin"
        self.resources_path = self.root / "resources.json"
        self.checkpoint = self.root / "checkpoint.json"

    def resources(self):
        return read_json(self.resources_path) if self.resources_path.exists() else []

    def apply(self, migration_plan):
        validate_plan(migration_plan, self.profile)
        # Strict independent target admission, without transformation rules.
        p = dict(self.profile)
        # The plan may install bundled CRDs, but may not perform implicit mappings.
        check = plan(migration_plan["resources"], p, {"install_bundled_crds": True}, "full")
        if not check["accepted"]:
            raise RecoveryError("Emulated admission rejected plan: " + str(check["rejections"]))
        write_json(self.resources_path, migration_plan["resources"])


def oracle(cluster, migration_plan, expected, service_url=None, slo_ms=1000):
    dimensions = {"resources": False, "data": False, "service": False, "health": False}
    errors = []
    try:
        validate_plan(migration_plan, cluster.profile)
        observed = cluster.resources()
        dimensions["resources"] = digest(observed) == migration_plan["config_hash"]
        dimensions["data"] = cluster.state.stat().st_size == expected["bytes"] and file_hash(cluster.state) == expected["sha256"]
    except (OSError, ValueError) as e:
        errors.append(str(e))
    def check(url):
        start = time.perf_counter()
        try:
            record = get_json(url + "/record?index=0")
            dimensions["service"] = record.get("sha256") == expected["record0_hash"] and record.get("bytes") == min(4096, expected["bytes"])
            healthy = get_json(url + "/healthz").get("healthy") is True
            dimensions["health"] = healthy and (time.perf_counter() - start) * 1000 <= slo_ms
        except (OSError, ValueError) as e:
            errors.append(str(e))
    if service_url:
        check(service_url)
    else:
        with RunningService(cluster.state) as app:
            check(app.url)
    return {"dimensions": dimensions, "accepted": all(dimensions.values()), "errors": errors}


def migrate(repository, backup_id, cluster, rules, expected):
    start = time.perf_counter()
    repo = repository if isinstance(repository, Repository) else Repository(repository)
    manifest = repo.verify(backup_id)
    p = plan(manifest["resources"], cluster.profile, rules)
    validate_plan(p, cluster.profile, rules)
    write_json(cluster.root / "plan.json", p)
    write_json(cluster.checkpoint, {"phase": "planned", "backup_id": backup_id, "plan_hash": p["plan_hash"]})
    # A retry repeats these idempotent steps from the verified repository artifact.
    repo.restore(backup_id, cluster.state)
    write_json(cluster.checkpoint, {"phase": "data-restored", "backup_id": backup_id, "plan_hash": p["plan_hash"]})
    cluster.apply(p)
    result = oracle(cluster, p, expected)
    write_json(cluster.checkpoint, {"phase": "accepted" if result["accepted"] else "rejected", "backup_id": backup_id, "plan_hash": p["plan_hash"]})
    result.update({"plan": p, "end_to_end_ms": (time.perf_counter() - start) * 1000})
    write_json(cluster.root / "result.json", result)
    if not result["accepted"]:
        raise RecoveryError("Application oracle rejected migration")
    return result
