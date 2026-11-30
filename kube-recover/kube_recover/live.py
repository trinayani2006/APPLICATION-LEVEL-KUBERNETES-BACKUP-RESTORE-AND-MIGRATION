"""Explicit-context kubectl adapter. Never changes the user's current context."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import socket
import subprocess
import time
import uuid

from .emulator import expected_state
from .fixtures import fixture, resource, workload
from .planner import clean, crd_entries, plan, validate_plan
from .repository import Repository
from .service import get_json, probe
from .util import RecoveryError, canonical, digest, file_hash, write_json


class Kubectl:
    def __init__(self, context):
        if not context or context.startswith("-"):
            raise RecoveryError("An explicit Kubernetes context is required")
        self.context = context

    def run(self, args, data=None, timeout=180):
        cmd = ["kubectl", "--context", self.context, "--request-timeout=30s", *args]
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
        if result.returncode:
            raise RecoveryError("kubectl failed: " + result.stderr.decode(errors="replace")[-2000:])
        return result.stdout

    def json(self, args):
        return json.loads(self.run(args))

    def apply(self, r, dry_run=False):
        args = ["apply", "--server-side", "--field-manager=kube-recover", "-f", "-"]
        if dry_run:
            args += ["--dry-run=server"]
        return self.run(args, canonical(r))


def discover(context, policy):
    """API discovery is observed; max capacity/modes are operator-supplied policy."""
    k = Kubectl(context)
    groups = k.json(["get", "--raw", "/apis"])
    versions = ["v1"] + [v["groupVersion"] for g in groups["groups"] for v in g["versions"]]
    resources = []
    for v in sorted(set(versions)):
        endpoint = "/api/v1" if v == "v1" else "/apis/" + v
        response = k.json(["get", "--raw", endpoint])
        for r in response["resources"]:
            if "/" not in r["name"] and "create" in r.get("verbs", []):
                resources.append({"apiVersion": v, "kind": r["kind"], "namespaced": r["namespaced"], "plural": r["name"]})
    crds = k.json(["get", "customresourcedefinitions", "-o", "json"])["items"]
    crd_index = {(e["apiVersion"], e["kind"]): e["crd"] for c in crds for e in crd_entries(c)}
    for r in resources:
        if (r["apiVersion"], r["kind"]) in crd_index:
            r["crd"] = crd_index[(r["apiVersion"], r["kind"])]
    observed_classes = {s["metadata"]["name"]: s for s in k.json(["get", "storageclasses", "-o", "json"])["items"]}
    classes = {}
    for name, limits in policy["storage_classes"].items():
        if name not in observed_classes:
            raise RecoveryError("Storage policy names an absent StorageClass: " + name)
        classes[name] = {**limits, "provisioner": observed_classes[name]["provisioner"]}
    namespaces = sorted(n["metadata"]["name"] for n in k.json(["get", "namespaces", "-o", "json"])["items"])
    return {"schema_version": 1, "name": context, "resources": resources, "crds": sorted(c["metadata"]["name"] for c in crds),
            "namespaces": namespaces, "allowed_namespaces": policy["allowed_namespaces"], "storage_classes": classes,
            "existing_resources": policy.get("existing_resources", [])}


def desired_subset(desired, observed):
    if isinstance(desired, dict):
        return isinstance(observed, dict) and all(k in observed and desired_subset(v, observed[k]) for k, v in desired.items())
    if isinstance(desired, list):
        return isinstance(observed, list) and len(desired) == len(observed) and all(desired_subset(a, b) for a, b in zip(desired, observed))
    return desired == observed


def verify_live(context, migration_plan, expected, url, count=100):
    validate_plan(migration_plan)
    k = Kubectl(context)
    resource_ok = True
    readiness = True
    for r in migration_plan["resources"]:
        args = ["get", r["kind"], r["metadata"]["name"], "-o", "json"]
        if r["metadata"].get("namespace"):
            args += ["-n", r["metadata"]["namespace"]]
        observed = k.json(args)
        resource_ok &= desired_subset(r, observed)
        if r["kind"] in {"Deployment", "StatefulSet"}:
            readiness &= observed.get("status", {}).get("readyReplicas", 0) >= r.get("spec", {}).get("replicas", 1)
    remote = get_json(url.rstrip("/") + "/state")
    healthy = get_json(url.rstrip("/") + "/healthz").get("healthy") is True
    service = probe(url.rstrip("/"), expected["record0_hash"], count)
    dimensions = {"resources": resource_ok, "data": remote.get("sha256") == expected["sha256"] and remote.get("bytes") == expected["bytes"],
                  "service": service["errors"] == 0, "health": readiness and healthy and service["passed"]}
    return {"accepted": all(dimensions.values()), "dimensions": dimensions, "service": service}


def writer_pod(namespace, image):
    return resource("Pod", "state-writer", ns=namespace, spec={"restartPolicy": "Never", "automountServiceAccountToken": False,
        "securityContext": {"runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001},
        "containers": [{"name": "writer", "image": image, "imagePullPolicy": "IfNotPresent",
                        "command": ["python", "-c", "import time; time.sleep(3600)"],
                        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"cpu": "500m", "memory": "256Mi"}},
                        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                        "volumeMounts": [{"name": "data", "mountPath": "/data"}]}],
        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "app-data"}}]})


def put_state(k, namespace, image, path):
    k.apply(writer_pod(namespace, image))
    k.run(["wait", "--for=condition=Ready", "pod/state-writer", "-n", namespace, "--timeout=180s"], timeout=200)
    program = "import sys,os,hashlib; p='/data/state.bin'; b=sys.stdin.buffer.read(); f=open(p+'.tmp','wb'); f.write(b); f.flush(); os.fsync(f.fileno()); f.close(); os.replace(p+'.tmp',p); print(hashlib.sha256(b).hexdigest())"
    observed = k.run(["exec", "-i", "-n", namespace, "state-writer", "--", "python", "-c", program], Path(path).read_bytes()).decode().strip()
    if observed != file_hash(path):
        raise RecoveryError("Live data transfer checksum mismatch")
    # Only this disposable helper pod is deleted, not a user workload or volume.
    k.run(["delete", "pod", "state-writer", "-n", namespace, "--wait=true", "--timeout=90s"])


def prepared_workload(namespace, storage_class, image):
    rs = workload(legacy=False, custom=False)
    for r in rs:
        if r["kind"] == "Namespace":
            r["metadata"]["name"] = namespace
            r["metadata"]["labels"] = {"app.kubernetes.io/managed-by": "kube-recover"}
        else:
            r["metadata"]["namespace"] = namespace
        if r["kind"] == "PersistentVolumeClaim":
            r["spec"]["storageClassName"] = storage_class
        if r["kind"] == "Deployment":
            pod = r["spec"]["template"]["spec"]
            pod["automountServiceAccountToken"] = False
            pod["securityContext"] = {"runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001}
            c = pod["containers"][0]
            c["image"] = image
            c["imagePullPolicy"] = "IfNotPresent"
            c["command"] = ["python", "-m", "kube_recover", "serve", "--state", "/data/state.bin", "--host", "0.0.0.0", "--port", "8080"]
            c["resources"] = {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"cpu": "500m", "memory": "256Mi"}}
            c["securityContext"] = {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}
            c["readinessProbe"] = {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 2}
            c["livenessProbe"] = {"httpGet": {"path": "/healthz", "port": 8080}, "initialDelaySeconds": 5, "periodSeconds": 10}
    return rs


def live_demo(source_context, target_context, source_class, target_class, image, output, probes=100):
    """Fresh isolated namespaces; real PVC copy + planner + HTTP oracle.

    This adapter is intentionally for the read-only fixture, not arbitrary live
    databases. Velero/CSI are separate integrations documented under deploy/.
    """
    out = Path(output)
    out.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:8]
    source_ns, target_ns = "kr-source-" + run_id, "kr-target-" + run_id
    src, dst = Kubectl(source_context), Kubectl(target_context)
    evidence = {"mode": "live-kubernetes-file-transfer", "source_context": source_context,
                "target_context": target_context, "source_namespace": source_ns, "target_namespace": target_ns,
                "cross_cluster": source_context != target_context, "image": image, "accepted": False}
    write_json(out / "live-result.json", evidence)
    policy = {"allowed_namespaces": [target_ns], "storage_classes": {target_class: {"max_capacity": "10Gi", "access_modes": ["ReadWriteOnce"]}}}
    tp = discover(target_context, policy)
    write_json(out / "target-profile.json", tp)
    # Check source class before creating anything.
    src.run(["get", "storageclass", source_class, "-o", "name"])
    rs = prepared_workload(source_ns, source_class, image)
    write_json(out / "source-manifest.json", rs)
    mapping = {"deployment_to_apps_v1": True, "namespace_map": {source_ns: target_ns}, "storage_map": {source_class: target_class}, "install_bundled_crds": False}
    p = plan(rs, tp, mapping)
    validate_plan(p)
    write_json(out / "plan.json", p)
    local = fixture(out / "source-state.bin")
    expected = expected_state(local)
    write_json(out / "expected-state.json", expected)
    for r in rs:
        if r["kind"] in {"Namespace", "ConfigMap", "PersistentVolumeClaim"}:
            src.apply(r)
    put_state(src, source_ns, image, local)
    for r in rs:
        if r["kind"] in {"Deployment", "Service"}:
            src.apply(r)
    src.run(["rollout", "status", "deployment/state-service", "-n", source_ns, "--timeout=180s"], timeout=200)
    # Export actual source objects and actual PVC bytes; ignore server-owned fields.
    exported = []
    for r in rs:
        args = ["get", r["kind"], r["metadata"]["name"], "-o", "json"]
        if r["kind"] != "Namespace":
            args += ["-n", source_ns]
        observed = src.json(args)
        # Capture application-owned desired fields from live objects, leaving defaults to target API.
        def project(template, value):
            if isinstance(template, dict):
                return {k: project(v, value[k]) for k, v in template.items()}
            if isinstance(template, list):
                return [project(v, value[i]) for i, v in enumerate(template)]
            return value
        exported.append(project(r, observed))
    downloaded = out / "downloaded-state.bin"
    downloaded.write_bytes(src.run(["exec", "-n", source_ns, "deployment/state-service", "--", "python", "-c", "import sys; sys.stdout.buffer.write(open('/data/state.bin','rb').read())"]))
    if file_hash(downloaded) != expected["sha256"]:
        raise RecoveryError("Source PVC differs from expected fixture")
    repo = Repository(out / "repository")
    backup = repo.backup(downloaded, exported)
    manifest = repo.verify(backup["backup_id"])
    p = plan(manifest["resources"], tp, mapping)
    validate_plan(p)
    write_json(out / "plan.json", p)
    restored = out / "restored-state.bin"
    repo.restore(backup["backup_id"], restored)
    for r in p["resources"]:
        if r["kind"] in {"Namespace", "ConfigMap", "PersistentVolumeClaim"}:
            dst.apply(r)
    put_state(dst, target_ns, image, restored)
    for r in p["resources"]:
        if r["kind"] in {"Deployment", "Service"}:
            dst.apply(r)
    dst.run(["rollout", "status", "deployment/state-service", "-n", target_ns, "--timeout=180s"], timeout=200)
    resource_ok = True
    for r in p["resources"]:
        args = ["get", r["kind"], r["metadata"]["name"], "-o", "json"]
        if r["kind"] != "Namespace":
            args += ["-n", target_ns]
        resource_ok &= desired_subset(r, dst.json(args))
    # Bind only to loopback. Retry readiness without fixed long sleeps.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log = (out / "port-forward.log").open("wb")
    process = subprocess.Popen(["kubectl", "--context", target_context, "port-forward", "-n", target_ns,
                                "service/state-service", f"{port}:8080", "--address=127.0.0.1"], stdout=log, stderr=log)
    try:
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                healthy = get_json(url + "/healthz", timeout=1)["healthy"]
                break
            except OSError:
                if process.poll() is not None:
                    raise RecoveryError("Port-forward terminated; see log")
                time.sleep(0.1)
        else:
            raise RecoveryError("Service probe readiness timeout")
        remote = get_json(url + "/state")
        service = probe(url, expected["record0_hash"], probes)
        dimensions = {"resources": resource_ok, "data": remote["sha256"] == expected["sha256"] and remote["bytes"] == expected["bytes"],
                      "service": service["errors"] == 0, "health": healthy and service["passed"]}
        evidence.update({"dimensions": dimensions, "accepted": all(dimensions.values()), "backup": backup, "service": service})
        write_json(out / "live-result.json", evidence)
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        log.close()
    if not evidence["accepted"]:
        raise RecoveryError("Live application oracle rejected migration")
    return evidence
