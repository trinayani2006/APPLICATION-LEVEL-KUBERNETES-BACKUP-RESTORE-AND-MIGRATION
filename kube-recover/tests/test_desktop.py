import json
import os
from http.server import ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from kube_recover.desktop import AppHandler, ConsoleHandler, Controller
from kube_recover.fixtures import fixture
from kube_recover.util import RecoveryError, file_hash, write_json


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = fixture(self.root / "source.bin", 2)
        self.target = self.root / "target.bin"
        self.urls = []
        for role, state in (("source", self.source), ("target", self.target)):
            server = ThreadingHTTPServer(("127.0.0.1", 0), AppHandler)
            server.state = state
            server.identity = {"role": role, "application_id": role + "-id", "protocol": "state-blocks-v1"}
            self.start_server(server)
            self.urls.append(f"http://127.0.0.1:{server.server_port}")
        self.controller = Controller(self.source, self.target, self.root / "data", *self.urls)

    def start_server(self, server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(5)))

    def job(self, action, method="chunked"):
        self.controller.submit(action, method)
        limit = time.monotonic() + 20
        while self.controller.busy and time.monotonic() < limit:
            time.sleep(0.01)
        self.assertFalse(self.controller.busy)
        return self.controller.saved

    def test_actual_http_and_volume_roundtrip(self):
        state = self.job("run")
        self.assertEqual(state["phase"], "accepted")
        self.assertEqual(file_hash(self.source), file_hash(self.target))
        self.assertTrue(all(state["last_result"]["dimensions"].values()))
        self.assertTrue(self.controller.status()["target_matches_backup"])
        self.assertEqual(state["migration"]["percent"], 100)
        self.assertTrue(state["migration"]["committed"])
        self.assertEqual(state["migration"]["stage"], "complete")

    def test_progress_counts_bytes_before_atomic_publish(self):
        for method in ("chunked", "snapshot"):
            backup = self.controller.repository.backup(self.source, [], method)
            self.target.write_bytes(b"old target")
            samples = []
            def progress(copied, total):
                samples.append((copied, total))
                self.assertEqual(self.target.read_bytes(), b"old target")
            self.controller.repository.restore(backup["backup_id"], self.target, progress=progress)
            self.assertEqual(samples[0][0], 0)
            self.assertEqual(samples[-1], (self.source.stat().st_size,) * 2)
            self.assertTrue(any(0 < n < total for n, total in samples))
            self.assertEqual(samples, sorted(samples))
            self.assertEqual(file_hash(self.source), file_hash(self.target))

    def test_real_corruption_detected_and_restored(self):
        self.job("run")
        self.assertEqual(self.job("corrupt")["phase"], "corrupted")
        self.assertFalse(self.controller.status()["target_matches_backup"])
        self.assertEqual(self.job("restore")["phase"], "accepted")
        self.assertTrue(self.controller.status()["target_matches_backup"])

    def test_missing_backup_fails(self):
        self.assertEqual(self.job("restore")["phase"], "failed")
        self.assertFalse(self.target.exists())

    def test_concurrent_action_rejected(self):
        self.controller.lock.acquire()
        try:
            with self.assertRaises(RecoveryError):
                self.controller.submit("run")
        finally:
            self.controller.lock.release()

    def test_repository_corruption_keeps_target_unchanged(self):
        self.job("run")
        expected = file_hash(self.target)
        obj = next((self.controller.repository.root / "objects").iterdir())
        obj.write_bytes(b"damaged")
        self.assertEqual(self.job("restore")["phase"], "failed")
        self.assertEqual(file_hash(self.target), expected)
        self.assertEqual(self.controller.saved["migration"]["percent"], 0)
        self.assertFalse(self.controller.saved["migration"]["committed"])

    def test_persistence_and_whole_file_method(self):
        self.job("run", "snapshot")
        restored_controller = Controller(self.source, self.target, self.root / "data", *self.urls)
        self.assertEqual(restored_controller.saved["last_backup"]["backup_id"], self.controller.saved["last_backup"]["backup_id"])
        self.assertTrue(restored_controller.status()["target_matches_backup"])

    def test_interrupted_job_detected_after_restart(self):
        self.controller.persist(phase="running")
        restored = Controller(self.source, self.target, self.root / "data", *self.urls)
        self.assertEqual(restored.saved["phase"], "interrupted")

    def test_api_rejects_missing_token_and_foreign_origin(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ConsoleHandler)
        server.controller = self.controller
        self.start_server(server)
        url = f"http://127.0.0.1:{server.server_port}/api/action"
        for headers in ({"Content-Type": "application/json"},
                        {"Content-Type": "application/json", "X-Recovery-Token": self.controller.csrf, "Origin": "https://elsewhere.example"}):
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(url, data=b'{"action":"run"}', headers=headers))
            self.assertEqual(caught.exception.code, 403)

    def test_velero_status_endpoint_reads_latest_accepted_run(self):
        runs = self.root / "velero-runs"
        old = runs / "velero-old"
        latest = runs / "velero-latest"
        old.mkdir(parents=True); latest.mkdir()
        write_json(old / "velero-result.json", {"accepted": False, "stage": "failed"})
        write_json(latest / "velero-result.json", {"accepted": True, "stage": "accepted",
            "source_context": "source", "target_context": "target", "backup_name": "backup",
            "restore_name": "restore", "target_namespace": "restored"})
        os.utime(latest / "velero-result.json", (time.time()+2, time.time()+2))
        previous = os.environ.get("VELERO_RUNS")
        os.environ["VELERO_RUNS"] = str(runs)
        self.addCleanup(lambda: os.environ.__setitem__("VELERO_RUNS", previous) if previous is not None else os.environ.pop("VELERO_RUNS", None))
        server = ThreadingHTTPServer(("127.0.0.1", 0), ConsoleHandler)
        server.controller = self.controller
        self.start_server(server)
        value = json.load(urlopen(f"http://127.0.0.1:{server.server_port}/api/velero"))
        self.assertTrue(value["accepted"])
        self.assertEqual(value["run"], "velero-latest")
        self.assertEqual(len(value["tool_calls"]), 5)


if __name__ == "__main__":
    unittest.main()
