"""Run actual Velero FSB/Kopia migration; never use the custom Repository."""
import json
from pathlib import Path
import socket
import subprocess
import time
import uuid

from .emulator import expected_state
from .fixtures import fixture
from .live import Kubectl, discover, prepared_workload, put_state, verify_live
from .planner import plan, validate_plan
from .util import RecoveryError, write_json
from .velero import bundle

TERMINAL_FAILURES = {"Failed", "PartiallyFailed", "FailedValidation", "Canceled"}


def transfer_progress(items):
    """Velero byte totals are unknown until discovery; never invent a percentage."""
    completed = sum(int(x.get("status", {}).get("progress", {}).get("bytesDone", 0)) for x in items)
    total = sum(int(x.get("status", {}).get("progress", {}).get("totalBytes", 0)) for x in items)
    return {"bytes_done": completed, "total_bytes": total,
            "percent": round(min(completed / total, 1) * 100, 1) if total else None,
            "volumes": [{"name": x["metadata"]["name"], "phase": x.get("status", {}).get("phase", "New")} for x in items]}


def wait_completed(k, kind, name, output, timeout=900):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        raw = k.run(["get", kind, name, "-n", "velero", "--ignore-not-found", "-o", "json"])
        found = json.loads(raw) if raw.strip() else {}
        status = found.get("status", {})
        write_json(output, found)
        phase = status.get("phase", "Waiting")
        if phase in TERMINAL_FAILURES:
            raise RecoveryError(f"Velero {kind}/{name}: {phase}; inspect {output}")
        if phase == "Completed":
            if status.get("errors", 0):
                raise RecoveryError(f"Velero {kind}/{name} completed with errors")
            return found
        print(json.dumps({"velero_resource": kind, "name": name, "phase": phase}), flush=True)
        time.sleep(2)
    raise RecoveryError(f"Timed out waiting for Velero {kind}/{name}")


def volume_evidence(k, kind, label, name, output):
    items = k.json(["get", kind, "-n", "velero", "-l", f"velero.io/{label}-name={name}", "-o", "json"])["items"]
    write_json(output, {"items": items, **transfer_progress(items)})
    if not items or any(i.get("status", {}).get("phase") != "Completed" for i in items):
        raise RecoveryError("Velero did not complete a volume transfer; metadata-only backup is not accepted")
    return transfer_progress(items)


def preflight(src, dst):
    locations = []
    for k in (src, dst):
        bsl = k.json(["get", "backupstoragelocation", "default", "-n", "velero", "-o", "json"])
        if bsl.get("status", {}).get("phase") != "Available":
            raise RecoveryError(f"Velero backup location unavailable on {k.context}")
        k.run(["rollout", "status", "deployment/velero", "-n", "velero", "--timeout=60s"])
        k.run(["rollout", "status", "daemonset/node-agent", "-n", "velero", "--timeout=60s"])
        locations.append(bsl["spec"])
    if locations[0].get("accessMode", "ReadWrite") != "ReadWrite":
        raise RecoveryError("Source backup location must be ReadWrite")
    if locations[1].get("accessMode") != "ReadOnly":
        raise RecoveryError("Target backup location must be ReadOnly")
    for key in ("provider", "objectStorage"):
        if locations[0].get(key) != locations[1].get(key):
            raise RecoveryError("Both clusters must share the same backup bucket and prefix")


def velero_demo(source_context, target_context, source_class, target_class, image, output, probes=100, timeout=900):
    if source_context == target_context or probes < 1 or timeout < 1:
        raise RecoveryError("Use distinct cluster contexts and positive probes/timeout")
    out = Path(output)
    if out.exists() and any(out.iterdir()):
        raise RecoveryError("Use a new empty output directory for each Velero run")
    out.mkdir(parents=True, exist_ok=True)
    src, dst = Kubectl(source_context), Kubectl(target_context)
    suffix = uuid.uuid4().hex[:10]
    source_ns, target_ns = "kr-vsource-" + suffix, "kr-vtarget-" + suffix
    name = "kr-velero-" + suffix
    evidence = {"engine": "velero-fsb-kopia", "accepted": False, "source_context": source_context,
        "target_context": target_context, "source_namespace": source_ns, "target_namespace": target_ns,
        "backup_name": name, "restore_name": name + "-restore", "stage": "preflight",
        "timeline": [], "tool_calls": []}
    def record(tool, context, operation, resource):
        evidence["tool_calls"].append({"time": time.time(), "tool": tool, "context": context,
            "operation": operation, "resource": resource})
    def stage(value, tool=None, context=None, operation=None, resource=None):
        evidence["stage"] = value
        evidence["timeline"].append({"time": time.time(), "stage": value})
        if tool:
            record(tool, context, operation, resource)
        write_json(out / "velero-result.json", evidence)
        print(json.dumps({"stage": value, "backup": name}), flush=True)
    stage("preflight")
    try:
        preflight(src, dst)
        # Different aliases can refer to the same cluster: check a cluster identity.
        if src.json(["get", "namespace", "kube-system", "-o", "json"])["metadata"]["uid"] == dst.json(["get", "namespace", "kube-system", "-o", "json"])["metadata"]["uid"]:
            raise RecoveryError("Source and target contexts refer to the same cluster")
        tp = discover(target_context, {"allowed_namespaces": [target_ns], "storage_classes": {
            target_class: {"max_capacity": "10Gi", "access_modes": ["ReadWriteOnce"]}}})
        src.run(["get", "storageclass", source_class])
        rs = prepared_workload(source_ns, source_class, image)
        migration = plan(rs, tp, {"namespace_map": {source_ns: target_ns},
            "storage_map": {source_class: target_class}, "install_bundled_crds": False})
        validate_plan(migration)
        write_json(out / "source-manifest.json", rs)
        write_json(out / "plan.json", migration)
        bundle(rs, migration, out / "bundle", name, "fsb")
        if dst.run(["get", "namespace", target_ns, "--ignore-not-found", "-o", "name"]).strip():
            raise RecoveryError("Target namespace already exists; refusing to overwrite")
        stage("prepare_source", "kubectl", source_context, "apply", source_ns)
        local = fixture(out / "source-state.bin")
        expected = expected_state(local)
        write_json(out / "expected-state.json", expected)
        # The default ServiceAccount is created asynchronously by Kubernetes.
        # Create it explicitly before the writer Pod so fast local clusters do
        # not intermittently reject the Pod immediately after Namespace apply.
        for r in rs:
            if r["kind"] == "Namespace":
                src.apply(r)
        src.apply({"apiVersion": "v1", "kind": "ServiceAccount",
            "metadata": {"name": "default", "namespace": source_ns}})
        for r in rs:
            if r["kind"] in {"ConfigMap", "PersistentVolumeClaim"}:
                src.apply(r)
        put_state(src, source_ns, image, local)
        for r in rs:
            if r["kind"] in {"Deployment", "Service"}:
                src.apply(r)
        src.run(["rollout", "status", "deployment/state-service", "-n", source_ns, "--timeout=180s"], timeout=200)
        stage("velero_backup", "Velero", source_context, "create Backup", name)
        src.apply(json.loads((out / "bundle/backup.json").read_text()))
        wait_completed(src, "backup", name, out / "backup-status.json", timeout)
        evidence["backup_volumes"] = volume_evidence(src, "podvolumebackups", "backup", name, out / "backup-volumes.json")
        stage("synchronize_backup", "MinIO", target_context, "synchronize backup", name)
        wait_completed(dst, "backup", name, out / "target-backup-status.json", timeout)
        dst.apply(json.loads((out / "bundle/modifiers-configmap.json").read_text()))
        restore = {"apiVersion": "velero.io/v1", "kind": "Restore", "metadata": {"name": name + "-restore", "namespace": "velero"},
            "spec": {"backupName": name, "namespaceMapping": {source_ns: target_ns},
                "resourceModifier": {"kind": "ConfigMap", "name": name + "-modifiers"}}}
        write_json(out / "restore.json", restore)
        stage("velero_restore", "Velero", target_context, "create Restore", name + "-restore")
        dst.apply(restore)
        wait_completed(dst, "restore", name + "-restore", out / "restore-status.json", timeout)
        evidence["restore_volumes"] = volume_evidence(dst, "podvolumerestores", "restore", name + "-restore", out / "restore-volumes.json")
        dst.run(["rollout", "status", "deployment/state-service", "-n", target_ns, "--timeout=180s"], timeout=200)
        stage("verify_application", "kubectl + HTTP oracle", target_context, "verify application", target_ns)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
        with (out / "port-forward.log").open("wb") as log:
            process = subprocess.Popen(["kubectl", "--context", target_context, "-n", target_ns,
                "port-forward", "service/state-service", f"{port}:8080", "--address=127.0.0.1"], stdout=log, stderr=log)
            try:
                from .service import get_json
                url = f"http://127.0.0.1:{port}"
                for _ in range(100):
                    try:
                        get_json(url + "/healthz", timeout=1); break
                    except OSError:
                        if process.poll() is not None: raise RecoveryError("Port-forward failed")
                        time.sleep(.1)
                else: raise RecoveryError("Target service unavailable")
                evidence.update(verify_live(target_context, migration, expected, url, probes))
            finally:
                process.terminate()
                try: process.wait(timeout=10)
                except subprocess.TimeoutExpired: process.kill(); process.wait()
        if not evidence["accepted"]:
            raise RecoveryError("Application verification rejected the Velero restore")
        stage("accepted")
        return evidence
    except Exception as e:
        evidence.update(accepted=False, error=str(e))
        stage("failed")
        raise
