"""Local, content-addressed research repository with verified atomic restore.

SHA-256 detects accidental corruption, not a malicious repository administrator.
One writer per repository is required; no encryption or automatic retention.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid

from .util import RecoveryError, atomic_bytes, digest, file_hash, read_json, write_json

CHUNK = 1024 * 1024


class Repository:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "objects").mkdir(exist_ok=True)
        (self.root / "backups").mkdir(exist_ok=True)

    def _backup_path(self, backup_id):
        if not re.fullmatch(r"[a-f0-9]{32}", backup_id):
            raise RecoveryError("Invalid backup ID")
        return self.root / "backups" / (backup_id + ".json")

    def _object_path(self, key):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise RecoveryError("Invalid content address")
        return self.root / "objects" / key

    def backup(self, state, resources, method="chunked"):
        if method not in {"snapshot", "chunked"}:
            raise RecoveryError("Method must be snapshot or chunked")
        start = time.perf_counter()
        state = Path(state)
        before = state.stat()
        expected = file_hash(state)
        backup_id = uuid.uuid4().hex
        keys, written = [], 0
        if method == "snapshot":
            # Snapshot-like whole-file copy, not a real CSI snapshot.
            final = self.root / "backups" / (backup_id + ".image")
            tmp = final.with_suffix(".pending")
            try:
                with state.open("rb") as src, tmp.open("wb") as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
                    dst.flush()
                    os.fsync(dst.fileno())
                if file_hash(tmp) != expected:
                    raise RecoveryError("Source changed during backup")
                os.replace(tmp, final)
            finally:
                tmp.unlink(missing_ok=True)
            written = before.st_size
        else:
            with state.open("rb") as src:
                for block in iter(lambda: src.read(CHUNK), b""):
                    key = hashlib.sha256(block).hexdigest()
                    keys.append(key)
                    obj = self._object_path(key)
                    if obj.exists():
                        if file_hash(obj) != key:
                            raise RecoveryError("Existing repository chunk is corrupt: " + key)
                    else:
                        atomic_bytes(obj, block)
                        written += len(block)
        after = state.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or file_hash(state) != expected:
            raise RecoveryError("Source is not quiesced; refusing inconsistent backup")
        manifest = {"schema_version": 1, "backup_id": backup_id, "method": method,
                    "state_hash": expected, "state_bytes": before.st_size, "chunks": keys,
                    "resources": resources, "resources_hash": digest(resources),
                    "bytes_written": written, "created_unix": time.time()}
        manifest["manifest_hash"] = digest(manifest)
        write_json(self._backup_path(backup_id), manifest)
        return {"backup_id": backup_id, "backup_ms": (time.perf_counter() - start) * 1000,
                "bytes_written": written, "state_hash": expected}

    def manifest(self, backup_id):
        m = read_json(self._backup_path(backup_id))
        if m.get("backup_id") != backup_id or m.get("manifest_hash") != digest({k: v for k, v in m.items() if k != "manifest_hash"}):
            raise RecoveryError("Backup manifest integrity failed")
        if m.get("resources_hash") != digest(m.get("resources")):
            raise RecoveryError("Resource integrity failed")
        if m.get("method") not in {"snapshot", "chunked"} or not isinstance(m.get("state_bytes"), int) or m["state_bytes"] < 0:
            raise RecoveryError("Invalid manifest structure")
        return m

    def _stream(self, m):
        if m["method"] == "snapshot":
            with (self.root / "backups" / (m["backup_id"] + ".image")).open("rb") as f:
                yield from iter(lambda: f.read(CHUNK), b"")
        else:
            for key in m["chunks"]:
                block = self._object_path(key).read_bytes()
                if len(block) > CHUNK or hashlib.sha256(block).hexdigest() != key:
                    raise RecoveryError("Chunk integrity failed: " + key)
                yield block

    def verify(self, backup_id):
        m = self.manifest(backup_id)
        h, size = hashlib.sha256(), 0
        for block in self._stream(m):
            h.update(block)
            size += len(block)
        if h.hexdigest() != m["state_hash"] or size != m["state_bytes"]:
            raise RecoveryError("Backup state checksum/size mismatch")
        return m

    def restore(self, backup_id, destination, progress=None):
        start = time.perf_counter()
        m = self.manifest(backup_id)
        if progress:
            progress(0, m["state_bytes"])
        destination = Path(destination)
        if destination.resolve().is_relative_to(self.root.resolve()):
            raise RecoveryError("Restore destination must be outside the repository")
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=destination.parent, prefix=".restore-")
        try:
            h, size = hashlib.sha256(), 0
            with os.fdopen(fd, "wb") as out:
                for block in self._stream(m):
                    h.update(block)
                    size += len(block)
                    out.write(block)
                    if progress:
                        progress(size, m["state_bytes"])
                out.flush()
                os.fsync(out.fileno())
            if h.hexdigest() != m["state_hash"] or size != m["state_bytes"]:
                raise RecoveryError("Restore verification failed; destination left unchanged")
            os.replace(tmp, destination)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return {"restore_ms": (time.perf_counter() - start) * 1000, "state_hash": m["state_hash"]}
