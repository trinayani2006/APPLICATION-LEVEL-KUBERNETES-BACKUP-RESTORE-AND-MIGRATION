"""Export a narrow, fail-closed Velero integration bundle.

This does not claim generic conversion of every planner operation into a Velero
restore modifier. Unsupported transformations stop bundle generation.
"""
import json
from pathlib import Path
import re

from .planner import validate_plan
from .util import RecoveryError, digest, write_json


def bundle(source, migration_plan, output, name, method="fsb"):
    validate_plan(migration_plan)
    if migration_plan["source_hash"] != digest(source):
        raise RecoveryError("Source manifests do not match the migration plan")
    if method not in {"fsb", "csi"} or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
        raise RecoveryError("Invalid method or backup name")
    supported = {"namespace-map-v1", "storage-class-v1"}
    if any(t["rule"] not in supported for t in migration_plan["transformations"]):
        raise RecoveryError("Velero bundle supports namespace/PVC class mappings only; API/CRD changes need a separate adapter")
    ns_map = {}
    for t in migration_plan["transformations"]:
        if t["rule"] == "namespace-map-v1":
            ns_map[t["before"]] = t["after"]
        if t["rule"] == "storage-class-v1" and "|PersistentVolumeClaim|" not in t["resource"]:
            raise RecoveryError("Velero adapter does not transform volumeClaimTemplates")
    source_namespaces = sorted({r["metadata"]["namespace"] for r in source if r["metadata"].get("namespace")})
    if len(source_namespaces) != 1:
        raise RecoveryError("Velero bundle requires exactly one application namespace")
    modifier_rules = []
    for original in source:
        if original["kind"] != "PersistentVolumeClaim":
            continue
        ns = original["metadata"]["namespace"]
        target_ns = ns_map.get(ns, ns)
        new = next(r for r in migration_plan["resources"] if r["kind"] == "PersistentVolumeClaim" and r["metadata"]["name"] == original["metadata"]["name"] and r["metadata"]["namespace"] == target_ns)
        old_class, new_class = original["spec"]["storageClassName"], new["spec"]["storageClassName"]
        if old_class != new_class:
            modifier_rules.append({"conditions": {"groupResource": "persistentvolumeclaims", "resourceNameRegex": "^" + re.escape(original["metadata"]["name"]) + "$", "namespaces": [ns]},
                                   "patches": [{"operation": "test", "path": "/spec/storageClassName", "value": old_class},
                                               {"operation": "replace", "path": "/spec/storageClassName", "value": new_class}]})
    annotations = {"recovery.example.io/plan-hash": migration_plan["plan_hash"]}
    backup = {"apiVersion": "velero.io/v1", "kind": "Backup", "metadata": {"name": name, "namespace": "velero", "annotations": annotations},
              "spec": {"includedNamespaces": source_namespaces, "storageLocation": "default", "ttl": "168h0m0s",
                       "defaultVolumesToFsBackup": method == "fsb", "snapshotVolumes": method == "csi"}}
    if method == "csi":
        backup["spec"]["snapshotMoveData"] = True
    modifiers = {"version": "v1", "resourceModifierRules": modifier_rules}
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name + "-modifiers", "namespace": "velero", "annotations": annotations},
          "data": {"modifiers.yaml": json.dumps(modifiers, indent=2)}}
    out = Path(output)
    write_json(out / "backup.json", backup)
    write_json(out / "modifiers-configmap.json", cm)
    write_json(out / "plan.json", migration_plan)
    command = ["velero", "--kubecontext", "TARGET_CONTEXT", "restore", "create", name + "-restore", "--from-backup", name,
               "--resource-modifier-configmap", name + "-modifiers", "--wait"]
    if ns_map:
        command += ["--namespace-mappings", ",".join(k + ":" + v for k, v in sorted(ns_map.items()))]
    write_json(out / "restore-command.json", command)
    return {"output": str(out.resolve()), "backup_name": name, "method": method, "restore_command": command,
            "note": "Apply backup on source, wait for Completed, wait for target backup synchronization, then apply modifiers and run restore. Run verify-live before accepting."}
