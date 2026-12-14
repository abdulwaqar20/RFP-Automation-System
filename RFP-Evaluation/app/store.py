"""Storage: SQLite for jobs, answers (with full history), reviewer decisions and the company profile; files for PDFs
and results.

Layout under DATA_DIR ($RFP_DATA_DIR, default ./data):
    app.db
    rfps/<id>/original.pdf, result.json, questions.json
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS rfps (
    id TEXT PRIMARY KEY, filename TEXT NOT NULL, sha256 TEXT NOT NULL, ocr INTEGER NOT NULL,
    status TEXT NOT NULL, stage TEXT, done INTEGER, total INTEGER, note TEXT, error TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS answers (
    rfp_id TEXT NOT NULL, qid TEXT NOT NULL, answer TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (rfp_id, qid)
);
CREATE TABLE IF NOT EXISTS answer_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, rfp_id TEXT NOT NULL, qid TEXT NOT NULL, answer TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    rfp_id TEXT NOT NULL, qid TEXT NOT NULL, decision TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (rfp_id, qid)
);
CREATE TABLE IF NOT EXISTS profile (
    key TEXT PRIMARY KEY, value TEXT NOT NULL, source_rfp TEXT, updated_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# the project folder, not the current folder: uploads and answers must be found wherever the app is started from
DEFAULT_DATA = Path(__file__).resolve().parents[1] / "data"


class Store:
    def __init__(self, data_dir: str | Path | None = None):
        self.dir = Path(data_dir or os.environ.get("RFP_DATA_DIR") or DEFAULT_DATA).resolve()
        (self.dir / "rfps").mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "app.db"
        self._lock = threading.Lock()
        self._json_cache: dict[Path, tuple[int, str]] = {}
        with self._conn() as c:
            c.executescript(SCHEMA)
            c.execute("PRAGMA journal_mode=WAL")

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def _write(self, sql: str, args: tuple = ()) -> None:
        with self._lock, self._conn() as c:
            c.execute(sql, args)

    # ---- RFP jobs ------------------------------------------------------------------------------------------
    def folder(self, rfp_id: str) -> Path:
        return self.dir / "rfps" / rfp_id

    def create_rfp(self, filename: str, sha256: str, ocr: bool) -> str:
        rfp_id = uuid.uuid4().hex[:12]
        self.folder(rfp_id).mkdir(parents=True)
        t = now()
        self._write("INSERT INTO rfps VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rfp_id, filename, sha256, int(ocr), "queued", "Waiting to start", 0, 0, "", None, t, t))
        return rfp_id

    def update_rfp(self, rfp_id: str, **fields) -> None:
        fields["updated_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._write(f"UPDATE rfps SET {cols} WHERE id=?", (*fields.values(), rfp_id))

    def get_rfp(self, rfp_id: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM rfps WHERE id=?", (rfp_id,)).fetchone()
        return dict(row) if row else None

    def list_rfps(self) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM rfps ORDER BY created_at DESC")]

    def find_ready_by_hash(self, sha256: str, ocr: bool) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM rfps WHERE sha256=? AND ocr=? AND status='ready' ORDER BY created_at DESC",
                            (sha256, int(ocr))).fetchone()
        return dict(row) if row else None

    def unfinished(self) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM rfps WHERE status IN ('queued','processing')")]

    def delete_rfp(self, rfp_id: str) -> None:
        import shutil
        with self._lock, self._conn() as c:
            for table in ("answers", "answer_log", "decisions"):
                c.execute(f"DELETE FROM {table} WHERE rfp_id=?", (rfp_id,))
            c.execute("DELETE FROM rfps WHERE id=?", (rfp_id,))
        shutil.rmtree(self.folder(rfp_id), ignore_errors=True)

    def save_json(self, rfp_id: str, name: str, data) -> None:
        path = self.folder(rfp_id) / name
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)

    def load_json(self, rfp_id: str, name: str):
        """Parsed file, cached until the file changes (the tender list reads every tender's files on each refresh).
        Returns a fresh copy, so callers may change it freely."""
        path = self.folder(rfp_id) / name
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return None
        cached = self._json_cache.get(path)
        if cached is None or cached[0] != stamp:
            cached = (stamp, path.read_text(encoding="utf-8"))
            self._json_cache[path] = cached
        return json.loads(cached[1])

    # ---- answers -------------------------------------------------------------------------------------------
    def answers(self, rfp_id: str) -> dict[str, dict]:
        with self._conn() as c:
            rows = c.execute("SELECT qid, answer, updated_at FROM answers WHERE rfp_id=?", (rfp_id,)).fetchall()
        return {r["qid"]: {**json.loads(r["answer"]), "updated_at": r["updated_at"]} for r in rows}

    def save_answer(self, rfp_id: str, qid: str, answer: dict) -> None:
        t, data = now(), json.dumps(answer, ensure_ascii=False)
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO answers VALUES (?,?,?,?) ON CONFLICT(rfp_id, qid) DO UPDATE SET answer=excluded.answer,"
                      " updated_at=excluded.updated_at", (rfp_id, qid, data, t))
            c.execute("INSERT INTO answer_log (rfp_id, qid, answer, at) VALUES (?,?,?,?)", (rfp_id, qid, data, t))

    def answer_history(self, rfp_id: str, qid: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT answer, at FROM answer_log WHERE rfp_id=? AND qid=? ORDER BY id",
                             (rfp_id, qid)).fetchall()
        return [{"answer": json.loads(r["answer"]), "at": r["at"]} for r in rows]

    # ---- reviewer decisions (where the RFP is unclear) ------------------------------------------------------
    def decisions(self, rfp_id: str) -> dict[str, dict]:
        with self._conn() as c:
            rows = c.execute("SELECT qid, decision, updated_at FROM decisions WHERE rfp_id=?", (rfp_id,)).fetchall()
        return {r["qid"]: {**json.loads(r["decision"]), "updated_at": r["updated_at"]} for r in rows}

    def save_decision(self, rfp_id: str, qid: str, decision: dict | None) -> None:
        """decision None removes it. Every change is also written to the answer history of the question."""
        t = now()
        logged = json.dumps({"reviewer_decision": decision}, ensure_ascii=False)
        with self._lock, self._conn() as c:
            if decision is None:
                c.execute("DELETE FROM decisions WHERE rfp_id=? AND qid=?", (rfp_id, qid))
            else:
                c.execute("INSERT INTO decisions VALUES (?,?,?,?) ON CONFLICT(rfp_id, qid) DO UPDATE SET "
                          "decision=excluded.decision, updated_at=excluded.updated_at",
                          (rfp_id, qid, json.dumps(decision, ensure_ascii=False), t))
            c.execute("INSERT INTO answer_log (rfp_id, qid, answer, at) VALUES (?,?,?,?)", (rfp_id, qid, logged, t))

    # ---- company profile -----------------------------------------------------------------------------------
    def profile(self) -> dict[str, dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM profile ORDER BY key").fetchall()
        return {r["key"]: {"value": json.loads(r["value"]), "source_rfp": r["source_rfp"],
                           "updated_at": r["updated_at"]} for r in rows}

    def save_profile(self, key: str, value, source_rfp: str | None) -> None:
        self._write("INSERT INTO profile VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                    "source_rfp=excluded.source_rfp, updated_at=excluded.updated_at",
                    (key, json.dumps(value, ensure_ascii=False), source_rfp, now()))

    def delete_profile(self, key: str) -> None:
        self._write("DELETE FROM profile WHERE key=?", (key,))
