"""Phase 1 - create one job folder per RFP."""
from __future__ import annotations

import re
import shutil
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from rfp_sys.config import SETTINGS, Settings
from rfp_sys.core.manifest import Manifest

SUBDIRS = [
    "input",              # the uploaded RFP (original, never modified)
    "parsed",             # Phase 2: pages.jsonl, tables, structure
    "chunks",             # Phase 3: chunks.jsonl
    "index/qdrant",       # Phase 4: embedded Qdrant storage
    "index/bm25",         # Phase 4: BM25 index files
    "requirements",       # Phase 6: requirements.json
    "sections",           # Phase 6: one file per generated section
    "validation",         # Phase 7: flags / review items
    "output",             # Phase 8: final DOCX / PDF
    "logs",
]


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "rfp"


def _public_config(settings: Settings) -> dict:
    """Config snapshot stored in the manifest (no secrets, no tunnel URL)."""
    d = asdict(settings)
    d["jobs_dir"] = str(settings.jobs_dir)
    d["kb_dir"] = str(settings.kb_dir)
    d["llm"].pop("base_url", None)
    d["llm"].pop("extra_headers", None)
    return d


class Project:
    def __init__(self, job_dir: Path):
        self.dir = job_dir
        self.manifest = Manifest.load(job_dir / "manifest.json")

    # convenient paths
    def path(self, *parts: str) -> Path:
        return self.dir.joinpath(*parts)

    @property
    def job_id(self) -> str:
        return self.manifest.data["job_id"]

    @property
    def rfp_path(self) -> Path:
        return self.path("input", self.manifest.data["rfp"]["file_name"])

    # ---------- lifecycle ----------
    @classmethod
    def create(cls, rfp_file: str | Path, name: str | None = None,
               settings: Settings = SETTINGS) -> "Project":
        rfp_file = Path(rfp_file)
        if not rfp_file.is_file():
            raise FileNotFoundError(rfp_file)
        if rfp_file.suffix.lower() != ".pdf":                 # ingest cannot read DOCX yet
            raise ValueError("Only .pdf RFPs are supported")

        job_id = f"{datetime.now():%Y%m%d-%H%M%S}-{slugify(name or rfp_file.stem)}"
        job_dir = settings.jobs_dir / job_id
        for sub in SUBDIRS:
            (job_dir / sub).mkdir(parents=True, exist_ok=True)
        shutil.copy2(rfp_file, job_dir / "input" / rfp_file.name)

        Manifest.create(
            job_dir / "manifest.json", job_id,
            job_dir / "input" / rfp_file.name, _public_config(settings),
        )
        return cls(job_dir)

    @classmethod
    def open(cls, job_id_or_path: str | Path, settings: Settings = SETTINGS) -> "Project":
        p = Path(job_id_or_path)
        if not p.is_dir():
            p = settings.jobs_dir / str(job_id_or_path)
        if not (p / "manifest.json").exists():
            raise FileNotFoundError(f"No job found at {p}")
        return cls(p)

    @classmethod
    def list_jobs(cls, settings: Settings = SETTINGS) -> list[str]:
        if not settings.jobs_dir.exists():
            return []
        return sorted(d.name for d in settings.jobs_dir.iterdir()
                      if (d / "manifest.json").exists())

    # ---------- resume helper ----------
    def run_stage(self, stage: str, fn, *, force: bool = False):
        """Run fn(project) once; skip if already done (resume). Marks status."""
        if self.manifest.is_done(stage) and not force:
            print(f"[skip] {stage} already done")
            return
        self.manifest.start(stage)
        try:
            artifacts = fn(self)
        except Exception as e:  # keep the failure in the manifest, then re-raise
            self.manifest.fail(stage, f"{type(e).__name__}: {e}")
            raise
        self.manifest.complete(stage, artifacts)