from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from . import fixtures
from .emulator import Cluster, expected_state, migrate
from .experiments import evaluate
from .planner import plan
from .repository import Repository
from .service import StateServer
from .util import RecoveryError, load_resources, read_json, write_json


def parser():
    p = argparse.ArgumentParser(prog="kube-recover", description="Compatibility-aware application recovery research toolkit")
    commands = p.add_subparsers(dest="command", required=True)
    c = commands.add_parser("init", help="Write example manifests, rules, target profiles and deterministic state")
    c.add_argument("--output", default="demo")
    c.add_argument("--mib", type=int, default=24)
    c = commands.add_parser("plan", help="Produce a hashed migration plan; exit 2 on rejection")
    c.add_argument("--resources", required=True)
    c.add_argument("--target", required=True)
    c.add_argument("--rules", required=True)
    c.add_argument("--output", required=True)
    c.add_argument("--variant", default="full", choices=["naive", "api", "api-storage", "full"])
    c = commands.add_parser("backup", help="Back up quiesced local state and manifests")
    c.add_argument("--repo", required=True)
    c.add_argument("--state", required=True)
    c.add_argument("--resources", required=True)
    c.add_argument("--method", choices=["snapshot", "chunked"], default="chunked")
    for command in ("verify-backup", "restore"):
        c = commands.add_parser(command)
        c.add_argument("--repo", required=True)
        c.add_argument("--backup-id", required=True)
        if command == "restore":
            c.add_argument("--output", required=True)
    c = commands.add_parser("migrate", help="Execute verified end-to-end emulator migration")
    c.add_argument("--repo", required=True)
    c.add_argument("--backup-id", required=True)
    c.add_argument("--target", required=True)
    c.add_argument("--rules", required=True)
    c.add_argument("--expected", required=True, help="Independent source expected-state JSON from init")
    c.add_argument("--output", required=True)
    c = commands.add_parser("evaluate", help="Run baselines, ablation, five faults, portability and HTTP probes")
    c.add_argument("--output", required=True)
    c.add_argument("--trials", type=int, default=30)
    c.add_argument("--probes", type=int, default=1000)
    c.add_argument("--mib", type=int, default=24)
    c = commands.add_parser("demo", help="One-command end-to-end emulator demonstration")
    c.add_argument("--output", default="demo-run")
    c = commands.add_parser("serve", help="Serve restored state over HTTP")
    c.add_argument("--state", required=True)
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8080)
    c = commands.add_parser("discover", help="Discover a live target using an explicit storage/namespace policy")
    c.add_argument("--context", required=True)
    c.add_argument("--policy", required=True)
    c.add_argument("--output", required=True)
    c = commands.add_parser("live-demo", help="Run the fixture through live PVC backup/migration in fresh namespaces")
    c.add_argument("--source-context", required=True)
    c.add_argument("--target-context", required=True)
    c.add_argument("--source-class", required=True)
    c.add_argument("--target-class", required=True)
    c.add_argument("--image", default="kube-recover:0.1.0")
    c.add_argument("--output", required=True)
    c.add_argument("--probes", type=int, default=100)
    c = commands.add_parser("velero-bundle", help="Export backup and restore modifiers from an accepted namespace/PVC mapping plan")
    c.add_argument("--source", required=True)
    c.add_argument("--plan", required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--method", choices=["fsb", "csi"], default="fsb")
    c.add_argument("--output", required=True)
    c = commands.add_parser("velero-demo", help="Run actual Velero FSB backup and cross-cluster restore in fresh namespaces")
    for name in ("source-context", "target-context", "source-class", "target-class", "output"):
        c.add_argument("--" + name, required=True)
    c.add_argument("--image", default="kube-recover:0.1.0")
    c.add_argument("--probes", type=int, default=100)
    c.add_argument("--timeout", type=int, default=900)
    c = commands.add_parser("verify-live", help="Run the four-dimensional oracle against the live fixture service")
    c.add_argument("--context", required=True)
    c.add_argument("--plan", required=True)
    c.add_argument("--expected", required=True)
    c.add_argument("--url", required=True)
    c.add_argument("--probes", type=int, default=100)
    c.add_argument("--output", required=True)
    return p


def execute(a):
    if a.command == "velero-demo":
        from .velero_live import velero_demo
        return velero_demo(a.source_context, a.target_context, a.source_class, a.target_class,
            a.image, a.output, a.probes, a.timeout)
    if a.command == "velero-bundle":
        from .velero import bundle
        return bundle(load_resources(a.source), read_json(a.plan), a.output, a.name, a.method)
    if a.command == "verify-live":
        from .live import verify_live
        result = verify_live(a.context, read_json(a.plan), read_json(a.expected), a.url, a.probes)
        write_json(a.output, result)
        return result
    if a.command == "init":
        root = Path(a.output)
        fixtures.export(root)
        state = fixtures.fixture(root / "state.bin", a.mib)
        result = expected_state(state)
        write_json(root / "expected-state.json", result)
        return {"output": str(root.resolve()), **result}
    if a.command == "plan":
        result = plan(load_resources(a.resources), read_json(a.target), read_json(a.rules), a.variant)
        write_json(a.output, result)
        return result
    if a.command == "backup":
        return Repository(a.repo).backup(a.state, load_resources(a.resources), a.method)
    if a.command == "verify-backup":
        m = Repository(a.repo).verify(a.backup_id)
        return {"verified": True, "backup_id": a.backup_id, "state_hash": m["state_hash"]}
    if a.command == "restore":
        return Repository(a.repo).restore(a.backup_id, a.output)
    if a.command == "migrate":
        return migrate(a.repo, a.backup_id, Cluster(a.output, read_json(a.target)), read_json(a.rules), read_json(a.expected))
    if a.command == "evaluate":
        result = evaluate(a.output, a.trials, a.probes, a.mib)
        return {"accepted": result["passed"], "output": str(Path(a.output).resolve()), "kpis": result["kpis"]}
    if a.command == "demo":
        root = Path(a.output)
        fixtures.export(root / "inputs")
        state = fixtures.fixture(root / "source" / "state.bin")
        expected = expected_state(state)
        write_json(root / "source" / "expected-state.json", expected)
        repo = Repository(root / "repository")
        b = repo.backup(state, fixtures.workload())
        result = migrate(repo, b["backup_id"], Cluster(root / "target", fixtures.target_profile()), fixtures.rules(), expected)
        return {"accepted": result["accepted"], "dimensions": result["dimensions"], "backup": b,
                "end_to_end_ms": result["end_to_end_ms"], "output": str(root.resolve())}
    if a.command == "serve":
        server = StateServer((a.host, a.port), a.state)
        print(f"State service on http://{a.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return {}
    if a.command == "discover":
        from .live import discover
        result = discover(a.context, read_json(a.policy))
        write_json(a.output, result)
        return {"output": a.output, "resource_types": len(result["resources"])}
    if a.command == "live-demo":
        from .live import live_demo
        result = live_demo(a.source_context, a.target_context, a.source_class, a.target_class, a.image, a.output, a.probes)
        return {k: v for k, v in result.items() if k != "service"}


def main():
    a = parser().parse_args()
    try:
        result = execute(a)
        print(json.dumps(result, indent=2))
        return 0 if result.get("accepted", True) else 2
    except (RecoveryError, OSError, KeyError, ValueError) as e:
        print(json.dumps({"accepted": False, "error": str(e)}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
