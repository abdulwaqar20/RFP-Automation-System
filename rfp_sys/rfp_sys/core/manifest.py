"""Phase 1 - manifest: tracks files, stage status and checkpoints for resume."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Pipeline stages, in order. Resume skips everything already "done".
STAGES = [
    "ingest",        # Phase 2: parse PDF/DOCX
    "chunk",         # Phase 3: chunk + metadata
    "index",         # Phase 4: BGE-M3 -> Qdrant, BM25
    "requirements",  # Phase 6: requirement extraction
    "generate",      # Phase 6: section generation
    "assemble",      # Word file
    "verify",        # Phase 7: checks
    "export",        # Phase 8: DOCX/PDF
]

PENDING, RUNNING, DONE, FAILED = "pending", "running", "done", "failed"

# Windows refuses to replace manifest.json while anything has it open (a status page reading it, an antivirus or
# indexer scanning it) and while two of our own threads save at once. Saves are therefore serialised per file and
# the final rename is retried for a few seconds before giving up.
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
RETRY_TRIES = 40
RETRY_FIRST_WAIT = 0.02          # seconds, grows x1.6 per try up to RETRY_MAX_WAIT
RETRY_MAX_WAIT = 0.5


def _lock_for(path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(path))
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _retry_permission(fn, tries: int = RETRY_TRIES):
    """Call fn(); on PermissionError wait and try again (the file is usually free a moment later)."""
    wait = RETRY_FIRST_WAIT
    for attempt in range(tries):
        try:
            return fn()
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(wait)
            wait = min(wait * 1.6, RETRY_MAX_WAIT)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


class Manifest:
    def __init__(self, path: Path, data: dict):
        self.path = path
        self.data = data
        self._lock = _lock_for(path)

    # ---------- create / load ----------
    @classmethod
    def create(cls, path: Path, job_id: str, rfp_file: Path, config_snapshot: dict) -> "Manifest":
        data = {
            "job_id": job_id,
            "created_at": _now(),
            "updated_at": _now(),
            "rfp": {
                "file_name": rfp_file.name,
                "sha256": sha256_file(rfp_file),
                "size_bytes": rfp_file.stat().st_size,
            },
            "config": config_snapshot,
            "stages": {s: {"status": PENDING} for s in STAGES},
            "artifacts": {},   # stage -> list of produced files (relative paths)
            "checkpoints": {}, # stage -> free-form progress, e.g. {"done_sections": [...]}
            "errors": [],
        }
        m = cls(path, data)
        m.save()
        return m

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        def read() -> dict:
            return json.loads(path.read_text(encoding="utf-8"))
        return cls(path, _retry_permission(read, tries=10))

    def save(self) -> None:
        """Atomic write so a crash never leaves a half-written manifest. One save at a time per file; the text is
        built while holding the lock so another thread cannot change the data halfway; the rename is retried."""
        with self._lock:
            self.data["updated_at"] = _now()
            text = json.dumps(self.data, indent=2, ensure_ascii=False)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(text)
                _retry_permission(lambda: os.replace(tmp, self.path))
            finally:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass                      # a leftover .tmp is harmless; never hide the real error

    # ---------- stage control ----------
    def status(self, stage: str) -> str:
        return self.data["stages"].get(stage, {}).get("status", PENDING)   # old manifests lack new stages

    def is_done(self, stage: str) -> bool:
        return self.status(stage) == DONE

    def start(self, stage: str) -> None:
        with self._lock:
            st = self.data["stages"].setdefault(stage, {})
            st.update(status=RUNNING, started_at=_now())
            st.pop("error", None)
            self.save()

    def complete(self, stage: str, artifacts: list[str] | None = None) -> None:
        with self._lock:
            st = self.data["stages"].setdefault(stage, {})
            st.update(status=DONE, finished_at=_now())
            if artifacts is not None:
                self.data["artifacts"][stage] = artifacts
            self.save()

    def fail(self, stage: str, error: str) -> None:
        with self._lock:
            self.data["stages"].setdefault(stage, {}).update(status=FAILED, error=error, finished_at=_now())
            self.data["errors"].append({"stage": stage, "error": error, "at": _now()})
            self.save()

    def reset(self, stage: str) -> None:
        """Mark a stage as not done, e.g. when its input has been rewritten."""
        with self._lock:
            self.data["stages"][stage] = {"status": PENDING}
            self.save()

    def next_stage(self) -> str | None:
        """First stage that is not done (running counts as interrupted)."""
        for s in STAGES:
            if not self.is_done(s):
                return s
        return None

    # ---------- checkpoints inside a stage ----------
    def set_checkpoint(self, stage: str, key: str, value) -> None:
        with self._lock:
            self.data["checkpoints"].setdefault(stage, {})[key] = value
            self.save()

    def get_checkpoint(self, stage: str, key: str, default=None):
        with self._lock:
            return self.data["checkpoints"].get(stage, {}).get(key, default)