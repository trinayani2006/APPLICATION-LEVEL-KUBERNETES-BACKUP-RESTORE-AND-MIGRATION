"""Versioned workload and the conference paper's three portability profiles."""
import copy
import random
from pathlib import Path

from .repository import CHUNK
from .util import write_json

SEED = 20260919


def fixture(path, mib=24, seed=SEED):
    if mib <= 0 or mib % 2:
        raise ValueError("Fixture size must be a positive even MiB count")
    rng = random.Random(seed)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Generate half the file, then repeat exactly, yielding 50% unique blocks.
    with path.open("wb") as f:
        for _ in range(mib // 2):
            f.write(rng.randbytes(CHUNK))
    with path.open("rb") as src, path.open("ab") as dst:
        for _ in range(mib // 2):
            dst.write(src.read(CHUNK))
    return path


def resource(kind, name, spec=None, api="v1", ns="legacy", **other):
    m = {"name": name}
    if ns:
        m["namespace"] = ns
    r = {"apiVersion": api, "kind": kind, "metadata": m, **other}
    if spec is not None:
        r["spec"] = spec
    return r


def workload(legacy=True, custom=True):
    ns = "legacy" if legacy else "recovered"
    data = [resource("Namespace", ns, ns=None),
            resource("ConfigMap", "app-config", ns=ns, data={"APP_MODE": "recovery"}),
            resource("PersistentVolumeClaim", "app-data", ns=ns, spec={"accessModes": ["ReadWriteOnce"],
                     "storageClassName": "gp2" if legacy else "standard-rwo", "resources": {"requests": {"storage": "1Gi"}}}),
            resource("Deployment", "state-service", api="extensions/v1beta1" if legacy else "apps/v1", ns=ns,
                     spec={"replicas": 1, "selector": {"matchLabels": {"app": "state-service"}},
                           "strategy": {"type": "Recreate"},
                           "template": {"metadata": {"labels": {"app": "state-service"}},
                                        "spec": {"containers": [{"name": "app", "image": "kube-recover:0.1.0",
                                            "envFrom": [{"configMapRef": {"name": "app-config"}}],
                                            "ports": [{"containerPort": 8080}],
                                            "volumeMounts": [{"name": "data", "mountPath": "/data"}]}],
                                            "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "app-data"}}]}}}),
            resource("Service", "state-service", ns=ns, spec={"selector": {"app": "state-service"}, "ports": [{"port": 8080, "targetPort": 8080}]})]
    if custom:
        data += [resource("CustomResourceDefinition", "checkpoints.recovery.example.io", ns=None, api="apiextensions.k8s.io/v1", spec={
            "group": "recovery.example.io", "scope": "Namespaced", "names": {"plural": "checkpoints", "singular": "checkpoint", "kind": "Checkpoint"},
            "versions": [{"name": "v1", "served": True, "storage": True, "schema": {"openAPIV3Schema": {"type": "object", "properties": {"spec": {"type": "object", "properties": {"generation": {"type": "integer"}}}}}}}]}),
            resource("Checkpoint", "application", api="recovery.example.io/v1", ns=ns, spec={"generation": 1})]
    return data


def target_profile(name="A"):
    classes = {"A": ("standard-rwo", ["ReadWriteOnce"], "recovered"),
               "B": ("portable", ["ReadWriteOnce", "ReadWriteMany"], "recovered"),
               "C": ("local-rwo", ["ReadWriteOnce"], "default")}
    sc, modes, ns = classes[name]
    resources = [{"apiVersion": "v1", "kind": k, "namespaced": k != "Namespace"}
                 for k in ["Namespace", "ConfigMap", "Secret", "Service", "PersistentVolumeClaim", "ServiceAccount", "Pod"]]
    resources += [{"apiVersion": "apps/v1", "kind": k, "namespaced": True} for k in ["Deployment", "StatefulSet"]]
    resources += [{"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition", "namespaced": False}]
    crds = [] if name == "C" else ["checkpoints.recovery.example.io"]
    if crds:
        resources += [{"apiVersion": "recovery.example.io/v1", "kind": "Checkpoint", "namespaced": True, "crd": crds[0]}]
    return {"schema_version": 1, "name": name, "resources": resources, "crds": crds,
            "namespaces": ["default"], "allowed_namespaces": [ns], "existing_resources": [],
            "storage_classes": {sc: {"max_capacity": "100Gi", "access_modes": modes,
                                      "volume_modes": ["Filesystem"], "provisioner": "emulator"}}}


def rules(name="A"):
    sc = {"A": "standard-rwo", "B": "portable", "C": "local-rwo"}[name]
    return {"schema_version": 1, "deployment_to_apps_v1": True, "storage_map": {"gp2": sc},
            "namespace_map": {"legacy": "default" if name == "C" else "recovered"}, "install_bundled_crds": True}


def challenge(kind):
    """Four balanced classes: compatible, API, storage, namespace + bundled CRD."""
    r = workload(legacy=False, custom=False)
    if kind == "api":
        next(x for x in r if x["kind"] == "Deployment")["apiVersion"] = "extensions/v1beta1"
    if kind == "storage":
        next(x for x in r if x["kind"] == "PersistentVolumeClaim")["spec"]["storageClassName"] = "gp2"
    if kind == "namespace-crd":
        r = workload(legacy=True, custom=True)
        for x in r:
            if x["kind"] == "Deployment":
                x["apiVersion"] = "apps/v1"
            if x["kind"] == "PersistentVolumeClaim":
                x["spec"]["storageClassName"] = "standard-rwo"
    p = target_profile("A")
    if kind == "namespace-crd":
        p["crds"] = []
        p["resources"] = [x for x in p["resources"] if x["kind"] != "Checkpoint"]
    return r, p


def export(directory):
    directory = Path(directory)
    write_json(directory / "source.json", workload())
    for name in "ABC":
        write_json(directory / f"target-{name}.json", target_profile(name))
        write_json(directory / f"rules-{name}.json", rules(name))
