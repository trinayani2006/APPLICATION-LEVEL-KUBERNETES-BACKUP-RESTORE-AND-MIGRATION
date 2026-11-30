"""Deterministic, explicit transformations and dependency-aware ordering.

Unknown APIs/kinds, ambiguous storage and missing dependencies are rejected.
Provider capacity/mode policy is supplied explicitly, never inferred from a
StorageClass name. CRD schema conversion is deliberately out of scope.
"""
from __future__ import annotations

import copy
from decimal import Decimal
import heapq
import re

from .util import RecoveryError, digest

RULE_VERSION = "2026-09-19.1"
CLUSTER_KINDS = {"Namespace", "CustomResourceDefinition", "StorageClass", "PersistentVolume", "ClusterRole", "ClusterRoleBinding"}
PHASE = {"Namespace": 0, "CustomResourceDefinition": 0, "Secret": 1, "ConfigMap": 1,
         "ServiceAccount": 1, "Role": 1, "RoleBinding": 2, "PersistentVolumeClaim": 2,
         "Deployment": 3, "StatefulSet": 3, "Job": 3, "Pod": 3, "Service": 4, "Ingress": 4}


def quantity(value):
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMGTPE]i|[kMGTPE]|[eE][+-]?[0-9]+)?", str(value))
    if not m:
        raise RecoveryError(f"Unsupported storage quantity: {value}")
    number, suffix = Decimal(m[1]), m[2] or ""
    if suffix.endswith("i"):
        number *= 1024 ** ("KMGTPE".index(suffix[0]) + 1)
    elif suffix.startswith(("e", "E")) and len(suffix) > 1:
        number *= Decimal(10) ** int(suffix[1:])
    elif suffix:
        number *= 1000 ** ("kMGTPE".index(suffix) + 1)
    if number <= 0:
        raise RecoveryError("Storage capacity must be positive")
    return int(number.to_integral_value(rounding="ROUND_CEILING"))


def identity(r):
    group = r["apiVersion"].split("/")[0] if "/" in r["apiVersion"] else ""
    return "|".join((group, r["kind"], r.get("metadata", {}).get("namespace", ""), r["metadata"]["name"]))


def clean(r):
    r = copy.deepcopy(r)
    r.pop("status", None)
    m = r.setdefault("metadata", {})
    for key in ("uid", "resourceVersion", "generation", "creationTimestamp", "deletionTimestamp", "managedFields", "selfLink"):
        m.pop(key, None)
    # Owner UIDs are cluster-local. Recreated controllers establish fresh owners.
    m.pop("ownerReferences", None)
    m.pop("finalizers", None)
    m.get("annotations", {}).pop("kubectl.kubernetes.io/last-applied-configuration", None)
    if r.get("kind") == "PersistentVolumeClaim":
        r.get("spec", {}).pop("volumeName", None)
        for k in list(m.get("annotations", {})):
            if k.startswith(("pv.kubernetes.io/", "volume.kubernetes.io/", "volume.beta.kubernetes.io/")):
                m["annotations"].pop(k)
    if r.get("kind") == "Service":
        s = r.get("spec", {})
        if s.get("clusterIP") != "None":
            s.pop("clusterIP", None)
            s.pop("clusterIPs", None)
        s.pop("healthCheckNodePort", None)
        for port in s.get("ports", []):
            port.pop("nodePort", None)
    return r


def crd_entries(r):
    s = r["spec"]
    return [{"apiVersion": s["group"] + "/" + v["name"], "kind": s["names"]["kind"],
             "namespaced": s["scope"] == "Namespaced", "crd": r["metadata"]["name"]}
            for v in s["versions"] if v.get("served")]


def pod_spec(r):
    if r["kind"] == "Pod":
        return r.get("spec", {})
    if r["kind"] in {"Deployment", "StatefulSet", "DaemonSet", "Job", "ReplicaSet"}:
        return r.get("spec", {}).get("template", {}).get("spec", {})
    if r["kind"] == "CronJob":
        return r.get("spec", {}).get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec", {})
    return {}


def references(r):
    """Known pod, RBAC, ingress, StatefulSet references plus explicit annotations."""
    ns = r.get("metadata", {}).get("namespace", "")
    refs = []
    def add(kind, name, namespace=ns, group="", optional=False):
        if name and not optional:
            refs.append("|".join((group, kind, namespace, name)))
    p = pod_spec(r)
    add("ServiceAccount", p.get("serviceAccountName"))
    for x in p.get("imagePullSecrets", []):
        add("Secret", x.get("name"))
    templates = {x["metadata"]["name"] for x in r.get("spec", {}).get("volumeClaimTemplates", [])}
    for v in p.get("volumes", []):
        pvc = v.get("persistentVolumeClaim", {}).get("claimName")
        if pvc not in templates:
            add("PersistentVolumeClaim", pvc)
        for key, kind, field in (("configMap", "ConfigMap", "name"), ("secret", "Secret", "secretName")):
            d = v.get(key, {})
            add(kind, d.get(field), optional=d.get("optional", False))
        for source in v.get("projected", {}).get("sources", []):
            for key, kind in (("configMap", "ConfigMap"), ("secret", "Secret")):
                d = source.get(key, {})
                add(kind, d.get("name"), optional=d.get("optional", False))
    for c in p.get("containers", []) + p.get("initContainers", []):
        for e in c.get("env", []):
            for key, kind in (("configMapKeyRef", "ConfigMap"), ("secretKeyRef", "Secret")):
                d = e.get("valueFrom", {}).get(key, {})
                add(kind, d.get("name"), optional=d.get("optional", False))
        for e in c.get("envFrom", []):
            for key, kind in (("configMapRef", "ConfigMap"), ("secretRef", "Secret")):
                d = e.get(key, {})
                add(kind, d.get("name"), optional=d.get("optional", False))
    if r["kind"] == "StatefulSet":
        add("Service", r.get("spec", {}).get("serviceName"))
    if r["kind"] in {"RoleBinding", "ClusterRoleBinding"}:
        ref = r.get("roleRef", {})
        add(ref.get("kind", "Role"), ref.get("name"), "" if ref.get("kind") == "ClusterRole" else ns, "rbac.authorization.k8s.io")
        for subject in r.get("subjects", []):
            if subject.get("kind") == "ServiceAccount":
                add("ServiceAccount", subject.get("name"), subject.get("namespace", ns))
    if r["kind"] == "Ingress":
        s = r.get("spec", {})
        add("Service", s.get("defaultBackend", {}).get("service", {}).get("name"))
        for rule in s.get("rules", []):
            for path in rule.get("http", {}).get("paths", []):
                add("Service", path.get("backend", {}).get("service", {}).get("name"))
        for tls in s.get("tls", []):
            add("Secret", tls.get("secretName"))
    explicit = r.get("metadata", {}).get("annotations", {}).get("recovery.example.io/depends-on", "")
    refs.extend(x.strip() for x in explicit.split(",") if x.strip())
    return set(refs)


def plan(resources, target, rules, variant="full"):
    if variant not in {"naive", "api", "api-storage", "full"}:
        raise RecoveryError("Unknown planner variant")
    source = copy.deepcopy(resources)
    rejected, changes, transformed = [], [], []
    api_enabled = variant != "naive"
    storage_enabled = variant in {"api-storage", "full"}
    full = variant == "full"
    catalog = {(x["apiVersion"], x["kind"]): x for x in target["resources"]}
    installed = set(target.get("crds", []))
    bundled = {}
    for r in source:
        if r.get("kind") == "CustomResourceDefinition" and full and rules.get("install_bundled_crds"):
            try:
                for entry in crd_entries(r):
                    bundled[(entry["apiVersion"], entry["kind"])] = entry
            except (KeyError, TypeError):
                rejected.append({"resource": "CRD", "reason": "Invalid bundled CRD"})
    def change(r, rule, before, after):
        changes.append({"resource": identity(r), "rule": rule, "before": before, "after": after})
    def storage(r, s):
        old = s.get("storageClassName")
        new = rules.get("storage_map", {}).get(old, old) if storage_enabled else old
        cap = target.get("storage_classes", {}).get(new)
        if not cap:
            raise RecoveryError(f"Unknown or unmapped StorageClass {old!r}")
        requested = quantity(s.get("resources", {}).get("requests", {}).get("storage", "0"))
        if requested > quantity(cap["max_capacity"]):
            raise RecoveryError(f"PVC exceeds policy maximum for {new}")
        modes = s.get("accessModes", [])
        if not modes or not set(modes).issubset(cap["access_modes"]):
            raise RecoveryError(f"Unsupported access modes for {new}: {modes}")
        if s.get("volumeMode", "Filesystem") not in cap.get("volume_modes", ["Filesystem"]):
            raise RecoveryError("Unsupported volume mode")
        if s.get("dataSource") or s.get("dataSourceRef") or s.get("selector"):
            raise RecoveryError("Provider-specific PVC source/selector requires an explicit adapter")
        if new != old:
            change(r, "storage-class-v1", old, new)
            s["storageClassName"] = new
    for raw in source:
        try:
            r = clean(raw)
            if not r.get("metadata", {}).get("name"):
                raise RecoveryError("Named resource required")
            old_api, kind = r["apiVersion"], r["kind"]
            if (old_api, kind) not in catalog and kind == "Deployment" and old_api in {"extensions/v1beta1", "apps/v1beta1", "apps/v1beta2"} and api_enabled:
                if rules.get("deployment_to_apps_v1") and ("apps/v1", kind) in catalog:
                    spec = r.setdefault("spec", {})
                    if "rollbackTo" in spec:
                        raise RecoveryError("Legacy rollbackTo has no lossless apps/v1 conversion")
                    labels = spec.get("template", {}).get("metadata", {}).get("labels", {})
                    if not spec.get("selector"):
                        if not labels:
                            raise RecoveryError("Cannot derive Deployment selector without labels")
                        spec["selector"] = {"matchLabels": copy.deepcopy(labels)}
                    r["apiVersion"] = "apps/v1"
                    change(r, "deployment-api-v1", old_api, "apps/v1")
            entry = catalog.get((r["apiVersion"], kind)) or bundled.get((r["apiVersion"], kind))
            if not entry:
                raise RecoveryError(f"Unsupported API/kind: {r['apiVersion']} {kind}")
            crd = entry.get("crd")
            if crd and crd not in installed and (r["apiVersion"], kind) not in bundled:
                raise RecoveryError(f"Missing CRD: {crd}")
            if kind in {"PersistentVolume", "StorageClass", "ClusterRole", "ClusterRoleBinding"}:
                raise RecoveryError("Cluster infrastructure/RBAC migration requires a separate reviewed adapter")
            if kind == "CustomResourceDefinition" and r["metadata"]["name"] not in installed:
                if not (full and rules.get("install_bundled_crds")):
                    raise RecoveryError("Bundled CRD installation disabled")
                if r["spec"].get("conversion", {}).get("strategy", "None") != "None":
                    raise RecoveryError("CRD conversion webhook migration unsupported")
                change(r, "bundled-crd-v1", "absent", "install")
            m = r["metadata"]
            if kind == "Namespace" or entry["namespaced"]:
                old_ns = m["name"] if kind == "Namespace" else m.get("namespace", "default")
                new_ns = rules.get("namespace_map", {}).get(old_ns, old_ns) if full else old_ns
                if new_ns not in target["allowed_namespaces"]:
                    raise RecoveryError(f"Namespace policy rejects {new_ns}")
                m["name" if kind == "Namespace" else "namespace"] = new_ns
                if old_ns != new_ns:
                    change(r, "namespace-map-v1", old_ns, new_ns)
                if kind == "RoleBinding":
                    for sub in r.get("subjects", []):
                        if sub.get("kind") == "ServiceAccount" and sub.get("namespace") in rules.get("namespace_map", {}) and full:
                            sub["namespace"] = rules["namespace_map"][sub["namespace"]]
                annotation = m.get("annotations", {}).get("recovery.example.io/depends-on")
                if annotation and full:
                    mapped = []
                    for ref in annotation.split(","):
                        parts = ref.strip().split("|")
                        if len(parts) != 4:
                            raise RecoveryError("Invalid explicit dependency identity")
                        parts[2] = rules.get("namespace_map", {}).get(parts[2], parts[2])
                        mapped.append("|".join(parts))
                    m["annotations"]["recovery.example.io/depends-on"] = ",".join(mapped)
            if kind == "Deployment":
                s = r.get("spec", {})
                labels = s.get("template", {}).get("metadata", {}).get("labels", {})
                selector = s.get("selector", {})
                if not selector or any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
                    raise RecoveryError("Deployment selector does not match pod labels")
                for expr in selector.get("matchExpressions", []):
                    k, op, vals = expr.get("key"), expr.get("operator"), expr.get("values", [])
                    ok = ((op == "In" and labels.get(k) in vals) or (op == "NotIn" and labels.get(k) not in vals)
                          or (op == "Exists" and k in labels) or (op == "DoesNotExist" and k not in labels))
                    if not ok:
                        raise RecoveryError("Deployment selector expression does not match pod labels")
            if kind == "PersistentVolumeClaim":
                storage(r, r["spec"])
            for claim in r.get("spec", {}).get("volumeClaimTemplates", []):
                storage(r, claim["spec"])
            transformed.append(r)
        except (RecoveryError, KeyError, TypeError) as e:
            rejected.append({"resource": raw.get("metadata", {}).get("name", "<invalid>"), "reason": str(e)})
    by_id = {}
    for r in transformed:
        key = identity(r)
        if key in by_id:
            rejected.append({"resource": key, "reason": "Duplicate or remapping collision"})
        by_id[key] = r
    external = set(target.get("existing_resources", []))
    external.update("|Namespace||" + ns for ns in target.get("namespaces", []))
    incoming, outgoing = {}, {k: [] for k in by_id}
    for key, r in by_id.items():
        deps = references(r)
        ns = r.get("metadata", {}).get("namespace")
        if ns:
            deps.add("|Namespace||" + ns)
        entry = bundled.get((r["apiVersion"], r["kind"]))
        if entry and entry["crd"] not in installed:
            deps.add("apiextensions.k8s.io|CustomResourceDefinition||" + entry["crd"])
        for dep in deps - by_id.keys() - external:
            rejected.append({"resource": key, "reason": "Missing dependency: " + dep})
        internal = deps & by_id.keys()
        incoming[key] = len(internal)
        for dep in internal:
            outgoing[dep].append(key)
    ready = [(PHASE.get(by_id[k]["kind"], 3), k) for k, count in incoming.items() if count == 0]
    heapq.heapify(ready)
    ordered = []
    while ready:
        _, key = heapq.heappop(ready)
        ordered.append(by_id[key])
        for child in outgoing[key]:
            incoming[child] -= 1
            if incoming[child] == 0:
                heapq.heappush(ready, (PHASE.get(by_id[child]["kind"], 3), child))
    if len(ordered) != len(by_id):
        rejected.append({"resource": "dependency-graph", "reason": "Dependency cycle"})
    result = {"schema_version": 1, "rule_version": RULE_VERSION, "variant": variant,
              "source_hash": digest(source), "target_hash": digest(target), "rules_hash": digest(rules),
              "resources": ordered, "operations": [identity(r) for r in ordered],
              "transformations": changes, "rejections": rejected, "accepted": not rejected,
              "config_hash": digest(ordered)}
    result["plan_hash"] = digest(result)
    return result


def validate_plan(p, target=None, rules=None):
    unsigned = {k: v for k, v in p.items() if k != "plan_hash"}
    if p.get("plan_hash") != digest(unsigned) or p.get("config_hash") != digest(p.get("resources")):
        raise RecoveryError("Plan drift or damaged plan digest")
    if not p.get("accepted") or p.get("rejections"):
        raise RecoveryError("Rejected plan cannot execute")
    if target is not None and p["target_hash"] != digest(target):
        raise RecoveryError("Target profile changed after planning")
    if rules is not None and p["rules_hash"] != digest(rules):
        raise RecoveryError("Rules changed after planning")
