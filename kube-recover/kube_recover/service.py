"""Read-only state application with independent health and business endpoints."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from .util import distribution, file_hash


class StateServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address, state):
        self.state = Path(state)
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        status = 200
        try:
            path = self.server.state
            if url.path == "/healthz":
                with path.open("rb") as f:
                    ok = bool(f.read(1))
                status = 200 if ok else 503
                value = {"healthy": ok}
            elif url.path == "/state":
                value = {"bytes": path.stat().st_size, "sha256": file_hash(path)}
            elif url.path == "/record":
                # A record is an addressed 4-KiB block; validates actual restored bytes.
                offset = int(parse_qs(url.query).get("index", ["0"])[0]) * 4096
                if offset < 0 or offset >= path.stat().st_size:
                    raise ValueError("Record index out of range")
                with path.open("rb") as f:
                    f.seek(offset)
                    data = f.read(4096)
                value = {"index": offset // 4096, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            else:
                status, value = 404, {"error": "Not found"}
        except (ValueError, OSError) as e:
            status, value = 503 if isinstance(e, OSError) else 400, {"error": str(e)}
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class RunningService:
    def __init__(self, state):
        self.server = StateServer(("127.0.0.1", 0), state)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def get_json(url, timeout=5):
    with urlopen(url, timeout=timeout) as response:
        return json.load(response)


def probe(url, expected_record_hash, count=1000, slo_ms=1000):
    times, errors = [], 0
    for _ in range(count):
        start = time.perf_counter()
        try:
            value = get_json(url + "/record?index=0")
            if value.get("sha256") != expected_record_hash:
                errors += 1
        except (OSError, ValueError):
            errors += 1
        times.append((time.perf_counter() - start) * 1000)
    percentiles = distribution(times)
    return {"count": count, "errors": errors, "error_rate": errors / count if count else None,
            "latency_ms": percentiles, "slo_ms": slo_ms, "passed": bool(count) and errors == 0 and percentiles["p95"] <= slo_ms,
            "raw_latency_ms": times}
