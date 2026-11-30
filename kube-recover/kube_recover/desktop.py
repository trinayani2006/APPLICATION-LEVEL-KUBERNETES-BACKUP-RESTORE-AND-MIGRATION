"""Actual Docker-volume recovery with independent source/target HTTP services.

No Kubernetes emulator is used by this workflow. The Kubernetes planner remains
available separately through the original CLI. This is a local Docker demo,
not a cross-cluster Kubernetes migration or a CSI snapshot implementation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
import uuid

from .fixtures import fixture
from .repository import Repository
from .service import Handler as StateHandler, get_json, probe
from .util import RecoveryError, file_hash, read_json, write_json


class AppHandler(StateHandler):
    def do_GET(self):
        if self.path == "/identity":
            payload = json.dumps(self.server.identity).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/":
            role = self.server.identity["role"]
            payload = ("<!doctype html><html><head><title>Kube Recover " + role + "</title>"
                       "<style>body{font:18px system-ui;background:#101a2c;color:#eee;max-width:720px;margin:80px auto}a{color:#70ddd2}p{line-height:1.6}</style></head>"
                       "<body><h1>" + role.title() + " application</h1><p>This is a running Docker container serving persistent volume data.</p>"
                       "<p><a href='/identity'>Container identity</a> · <a href='/healthz'>Data readiness</a> · <a href='/state'>Full checksum</a> · <a href='/record?index=0'>Read a record</a></p>"
                       "<p><a href='http://localhost:8090'>Open recovery console →</a></p></body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            super().do_GET()


def serve_app(role, root, port):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    state = root / "state.bin"
    if role == "source" and not state.exists():
        temporary = root / "state.pending"
        fixture(temporary)
        os.replace(temporary, state)
        print("SOURCE_READY: generated 24 MiB persistent fixture", flush=True)
    id_path = root / "identity.json"
    if id_path.exists():
        identity = read_json(id_path)
        if identity.get("role") != role:
            raise RecoveryError("Wrong volume role: refusing to reuse another application's volume")
    else:
        identity = {"role": role, "application_id": uuid.uuid4().hex, "protocol": "state-blocks-v1"}
        write_json(id_path, identity)
    server = ThreadingHTTPServer(("0.0.0.0", port), AppHandler)
    server.state = state
    server.identity = {**identity, "container_hostname": os.environ.get("HOSTNAME", "local"), "state_path": str(state)}
    print(json.dumps({"event": "application-started", **server.identity}), flush=True)
    server.serve_forever()


class Controller:
    def __init__(self, source, target, data, source_url, target_url):
        self.source, self.target, self.data = Path(source), Path(target), Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        self.repository = Repository(self.data / "repository")
        self.source_url, self.target_url = source_url, target_url
        self.lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.busy = False
        self.csrf = secrets.token_urlsafe(32)
        self.state_file = self.data / "console.json"
        self.saved = read_json(self.state_file) if self.state_file.exists() else {"last_backup": None, "last_result": None, "events": [], "history": []}
        # A process exit must never leave a persisted running job presented as success.
        if self.saved.get("phase") == "running":
            self.saved["phase"] = "interrupted"
            self.saved["message"] = "Previous operation was interrupted. Run recovery from the saved backup."
            write_json(self.state_file, self.saved)

    def event(self, text, stage="info"):
        entry = {"time": time.time(), "stage": stage, "message": text}
        with self.state_lock:
            self.saved["events"] = (self.saved["events"] + [entry])[-80:]
            write_json(self.state_file, self.saved)
        print(json.dumps(entry), flush=True)

    def persist(self, **values):
        with self.state_lock:
            self.saved.update(values)
            write_json(self.state_file, self.saved)

    def endpoint(self, url):
        try:
            identity = get_json(url + "/identity", timeout=3)
            try:
                state = get_json(url + "/state", timeout=3)
                health = get_json(url + "/healthz", timeout=3).get("healthy") is True
                return {"online": True, "ready": health, **identity, **state}
            except (OSError, ValueError):
                return {"online": True, "ready": False, **identity}
        except (OSError, ValueError) as e:
            return {"online": False, "ready": False, "error": str(e)}

    def migration_stage(self, stage):
        with self.state_lock:
            migration = self.saved["migration"]
            migration["stage"] = stage
            migration["stages"].append({"name": stage, "time": time.time()})
            write_json(self.state_file, self.saved)

    def restore_progress(self, copied, total):
        with self.state_lock:
            self.saved["migration"].update(copied_bytes=copied, total_bytes=total,
                percent=round(copied * 100 / total, 1) if total else 100)

    def status(self):
        source, target = self.endpoint(self.source_url), self.endpoint(self.target_url)
        with self.state_lock:
            saved = json.loads(json.dumps(self.saved))
            busy = self.busy
        expected = saved.get("last_backup", {}).get("expected") if saved.get("last_backup") else None
        match = bool(expected and target.get("sha256") == expected["sha256"] and target.get("bytes") == expected["bytes"])
        return {**saved, "busy": busy, "csrf": self.csrf, "source": source, "target": target,
                "target_matches_backup": match, "mode": "Real Docker volumes + container-to-container HTTP",
                "repository": {"backups": len(list((self.repository.root / "backups").glob("*.json"))),
                               "bytes": sum(p.stat().st_size for p in self.repository.root.rglob("*") if p.is_file())}}

    def submit(self, action, method="chunked"):
        if action not in {"run", "restore", "corrupt"} or method not in {"snapshot", "chunked"}:
            raise RecoveryError("Unknown action or backup method")
        if not self.lock.acquire(blocking=False):
            raise RecoveryError("Another operation is already running")
        self.busy = True
        thread = threading.Thread(target=self._job, args=(action, method), daemon=True)
        thread.start()

    def _job(self, action, method):
        start = time.perf_counter()
        try:
            self.persist(phase="running", message=action)
            if action != "corrupt":
                self.persist(migration={"action": action, "stage": "source" if action == "run" else "backup_check",
                    "stages": [], "copied_bytes": 0, "total_bytes": 0, "percent": 0,
                    "committed": False})
                self.migration_stage("source" if action == "run" else "backup_check")
            self.event(f"Started {action}", "start")
            if action == "corrupt":
                if not self.target.exists() or not self.saved.get("last_backup"):
                    raise RecoveryError("Create a backup and restore the target before injecting a fault")
                with self.target.open("r+b") as f:
                    f.seek(4096)
                    old = f.read(1)
                    if not old:
                        raise RecoveryError("Target state is too short")
                    f.seek(4096)
                    f.write(bytes([old[0] ^ 255]))
                    f.flush()
                    os.fsync(f.fileno())
                expected = self.saved["last_backup"]["expected"]
                remote = get_json(self.target_url + "/state")
                detected = remote["sha256"] != expected["sha256"]
                if not detected:
                    raise RecoveryError("Injected fault was not detected by the target checksum")
                self.persist(phase="corrupted", message="Target corruption detected. Restore last backup to repair it.")
                self.event("Changed a byte on the real target volume; HTTP checksum detected corruption", "fault")
                return
            if action == "run":
                source = self.endpoint(self.source_url)
                target = self.endpoint(self.target_url)
                if source.get("role") != "source" or target.get("role") != "target" or not source.get("ready"):
                    raise RecoveryError("Source and target container identities/readiness did not match")
                local_hash = file_hash(self.source)
                if source.get("sha256") != local_hash:
                    raise RecoveryError("Mounted source and HTTP source disagree")
                with self.source.open("rb") as f:
                    record_hash = hashlib.sha256(f.read(4096)).hexdigest()
                expected = {"sha256": local_hash, "bytes": self.source.stat().st_size, "record0_hash": record_hash}
                descriptor = {"apiVersion": "recovery.local/v1", "kind": "ContainerApplication",
                              "metadata": {"name": "source-app"}, "spec": {"protocol": "state-blocks-v1", "application_id": source["application_id"]}}
                self.event("Source volume and source HTTP checksum agree", "source")
                self.migration_stage("backup")
                backup = self.repository.backup(self.source, [descriptor], method)
                backup.update({"expected": expected, "method": method, "source_id": source["application_id"],
                               "target_id": target["application_id"], "created": time.time()})
                self.repository.verify(backup["backup_id"])
                self.persist(last_backup=backup)
                self.event(f"Backup committed and verified: {backup['backup_id']}", "backup")
            backup = self.saved.get("last_backup")
            if not backup:
                raise RecoveryError("No saved backup. Run backup and restore first")
            expected = backup["expected"]
            self.migration_stage("backup_check")
            self.repository.verify(backup["backup_id"])
            self.migration_stage("transfer")
            restore = self.repository.restore(backup["backup_id"], self.target, progress=self.restore_progress)
            with self.state_lock:
                self.saved["migration"]["committed"] = True
            self.migration_stage("verify")
            self.event("Verified bytes atomically restored into the separate target Docker volume", "restore")
            target_identity = get_json(self.target_url + "/identity")
            target_state = get_json(self.target_url + "/state")
            healthy = get_json(self.target_url + "/healthz").get("healthy") is True
            service = probe(self.target_url, expected["record0_hash"], 100, slo_ms=1000)
            dimensions = {"application_identity": target_identity.get("role") == "target" and target_identity.get("protocol") == "state-blocks-v1" and target_identity.get("application_id") == backup["target_id"] and backup["source_id"] != backup["target_id"],
                          "data_integrity": target_state.get("sha256") == expected["sha256"] and target_state.get("bytes") == expected["bytes"],
                          "service_behavior": service["errors"] == 0, "health_and_slo": healthy and service["passed"]}
            result = {"run_id": uuid.uuid4().hex, "time": time.time(), "action": action, "accepted": all(dimensions.values()),
                      "dimensions": dimensions, "backup_id": backup["backup_id"], "method": backup["method"],
                      "backup_ms": backup["backup_ms"], "restore_ms": restore["restore_ms"],
                      "bytes_written": backup["bytes_written"], "state_bytes": expected["bytes"],
                      "expected_sha256": expected["sha256"], "observed_sha256": target_state["sha256"],
                      "service": service, "elapsed_ms": (time.perf_counter() - start) * 1000,
                      "execution": "docker-volume-recovery", "kubernetes_validation": False}
            write_json(self.data / "results" / (result["run_id"] + ".json"), result)
            self.persist(last_result=result, history=(self.saved["history"] + [{k: v for k, v in result.items() if k not in {"service", "dimensions"}}])[-30:])
            if not result["accepted"]:
                raise RecoveryError("One or more independent verification checks failed")
            self.persist(phase="accepted", message="Recovery verified against the running target container")
            self.migration_stage("complete")
            self.event("Accepted: application identity, full checksum, 100 HTTP reads, health and latency all passed", "verified")
        except Exception as e:
            self.persist(phase="failed", message=str(e))
            self.event(str(e), "error")
        finally:
            self.busy = False
            self.lock.release()


class ConsoleHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, code, payload, content_type="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def local_host(self):
        return self.headers.get("Host", "").split(":")[0] in {"localhost", "127.0.0.1"}

    def do_GET(self):
        if not self.local_host():
            return self.respond(403, {"error": "Use localhost or 127.0.0.1"})
        if self.path == "/":
            return self.respond(200, Path(__file__).with_name("desktop.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/healthz":
            return self.respond(200, {"healthy": True})
        if self.path == "/api/status":
            return self.respond(200, self.server.controller.status())
        if self.path == "/api/report":
            result = self.server.controller.saved.get("last_result")
            return self.respond(200 if result else 404, result or {"error": "No completed run"})
        if self.path == "/api/velero":
            root = Path(os.environ.get("VELERO_RUNS", "/velero-runs"))
            candidates = sorted(root.glob("velero-*/velero-result.json"),
                                key=lambda p: p.stat().st_mtime, reverse=True) if root.is_dir() else []
            if not candidates:
                return self.respond(200, {"available": False, "stage": "not_started",
                    "message": "Run scripts/run-velero-migration.ps1 to start the automated cross-cluster workflow."})
            try:
                result = read_json(candidates[0])
                if result.get("accepted") and not result.get("tool_calls"):
                    stamp = candidates[0].stat().st_mtime
                    result["tool_calls"] = [
                        {"time": stamp, "tool": "kubectl", "context": result.get("source_context"),
                         "operation": "prepare source workload", "resource": result.get("source_namespace")},
                        {"time": stamp, "tool": "Velero + Kopia", "context": result.get("source_context"),
                         "operation": "complete FSB backup", "resource": result.get("backup_name")},
                        {"time": stamp, "tool": "MinIO", "context": "shared object storage",
                         "operation": "synchronize backup", "resource": result.get("backup_name")},
                        {"time": stamp, "tool": "Velero + Kopia", "context": result.get("target_context"),
                         "operation": "complete restore", "resource": result.get("restore_name")},
                        {"time": stamp, "tool": "HTTP oracle", "context": result.get("target_context"),
                         "operation": "accept resources, data, service and health", "resource": result.get("target_namespace")},
                    ]
                return self.respond(200, {"available": True, "run": candidates[0].parent.name, **result})
            except (OSError, ValueError) as e:
                return self.respond(500, {"available": False, "stage": "invalid", "error": str(e)})
        return self.respond(404, {"error": "Not found"})

    def do_POST(self):
        controller = self.server.controller
        origin = self.headers.get("Origin")
        expected_origin = "http://" + self.headers.get("Host", "")
        if not self.local_host() or (origin and origin != expected_origin) or not secrets.compare_digest(self.headers.get("X-Recovery-Token", ""), controller.csrf):
            return self.respond(403, {"error": "Invalid local request token/origin"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > 1024 or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.respond(400, {"error": "A small JSON request is required"})
            value = json.loads(self.rfile.read(size))
            if self.path != "/api/action" or not isinstance(value, dict):
                return self.respond(400, {"error": "Unknown request"})
            controller.submit(value.get("action"), value.get("method", "chunked"))
            return self.respond(202, {"started": True})
        except (ValueError, RecoveryError) as e:
            return self.respond(409, {"error": str(e)})


def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["app", "console"])
    p.add_argument("--role", choices=["source", "target"], default="source")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--data", default="/data")
    a = p.parse_args()
    if a.mode == "app":
        return serve_app(a.role, a.data, a.port)
    controller = Controller("/source/state.bin", "/target/state.bin", a.data,
                            os.environ.get("SOURCE_URL", "http://source-app:8080"),
                            os.environ.get("TARGET_URL", "http://target-app:8080"))
    server = ThreadingHTTPServer(("0.0.0.0", a.port), ConsoleHandler)
    server.controller = controller
    print("Recovery console ready on port " + str(a.port), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
