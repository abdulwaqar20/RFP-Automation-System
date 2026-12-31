"""FastAPI front end for the RFP proposal pipeline.

    pip install fastapi uvicorn python-multipart
    uvicorn rfp_sys.api.main:app --reload --port 8000        # docs at http://localhost:8000/docs

Typical flow
    POST /jobs                      upload the RFP (pdf/docx)          -> job_id
    POST /kb/preview                copy every approved SCS segment into kb_preview.docx and verify it
    GET/PUT /kb/rules               read / save data/knowledge_base/kb_rules.yaml (rebuilds kb_map.json)
    GET  /jobs/{id}/validation      validation report of the last assemble
    POST /jobs/{id}/pipeline        ingest -> chunk -> index -> requirements -> generate -> assemble
        or one stage at a time: POST /jobs/{id}/run/{stage}
    GET  /jobs/{id}                 stage status + what is running
    GET  /jobs/{id}/log             tail of the run log
    GET  /jobs/{id}/view            browser page: start generation and read paragraphs as they appear
    GET  /jobs/{id}/live            progress events of the running generation (the page polls this)
    GET  /jobs/{id}/preview         text the model is writing right now
    GET  /jobs/{id}/proposal        every generated subsection saved so far
    GET  /jobs/{id}/outline         every heading with its approved SCS text and generated paragraphs
    GET  /jobs/{id}/download/proposal_draft.docx   (also validation_report.md, vendor_confirm.csv, ...)

Works on its own (/) or mounted by gateway.py at /stage2. When mounted, jobs come only from the
Stage 1 handoff (create_job_from_pdf_path); POST /jobs is refused.

Runs are background threads and only one runs at a time (the embedded Qdrant folder, the
Colab LLM and the console log are not shared safely). Everything else is a thin wrapper over
the same functions cli.py uses, so CLI and API give identical results.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

import yaml

from rfp_sys import cli
from rfp_sys.core import health
from rfp_sys.proposal import kb
from rfp_sys.config import SETTINGS
from rfp_sys.core.manifest import STAGES
from rfp_sys.core.project import Project

app = FastAPI(title="RFP proposal pipeline", version="1.0")

RUNNABLE = ["ingest", "chunk", "index", "requirements", "generate", "assemble"]
JOB_ID_RE = re.compile(r"^\d{8}-\d{6}-[a-z0-9-]+$")
DOWNLOADS = {
    "requirements.json": "requirements/requirements.json",
    "requirements.csv": "requirements/requirements.csv",
    "requirements_report.json": "requirements/requirements_report.json",
    "mapping.json": "proposal/mapping.json",
    "ledger.csv": "proposal/ledger.csv",
    "ledger.json": "proposal/ledger.json",
    "report.json": "proposal/report.json",
    "vendor_inputs.csv": "proposal/vendor_inputs.csv",
    "kb_copy_check.json": "validation/kb_copy_check.json",
    "validation_report.md": "validation/validation_report.md",
    "validation_report.json": "validation/validation_report.json",
    "vendor_confirm.csv": "validation/vendor_confirm.csv",
    "proposal_draft.docx": "output/proposal_draft.docx",
}

# ------------------------------------------------------------------ run state
RUN_LOCK = threading.Lock()
STATE: dict[str, dict] = {}          # job_id -> last run info (in memory)


class RunOptions(BaseModel):
    force: bool = False
    limit: int | None = Field(None, description="requirements / generate: only the first N (test run)")
    include_all: bool = Field(False, description="requirements: also read ITB / GCC / SCC / forms")
    dry_run: bool = Field(False, description="requirements / generate: show the plan only")
    replan: bool = Field(False, description="generate: rebuild proposal/mapping.json")
    apply_semantic: bool = Field(False, description="generate: place requirements chosen by the semantic fallback (default: report only)")
    redo: bool = Field(False, description="generate: rewrite subsections even if inputs are unchanged")
    section: list[str] | None = Field(None, description="generate: subsection ids or title text, e.g. ['3.6']")


class _Tee(io.TextIOBase):
    """Console output of a stage goes into <job>/logs/run.log."""
    def __init__(self, path: Path):
        self.f = path.open("a", encoding="utf-8", buffering=1)

    def write(self, s: str) -> int:
        self.f.write(s)
        return len(s)

    def flush(self) -> None:
        self.f.flush()

    def close(self) -> None:
        if not self.f.closed:
            self.f.flush()
            self.f.close()


def get_project(job_id: str) -> Project:
    if not JOB_ID_RE.match(job_id):                 # no path tricks: only ids we generated
        raise HTTPException(400, "Invalid job id")
    try:
        return Project.open(SETTINGS.jobs_dir / job_id)
    except FileNotFoundError:
        raise HTTPException(404, f"No job {job_id}")


def _namespace(job_id: str, stage: str, o: RunOptions) -> argparse.Namespace:
    return argparse.Namespace(job=job_id, stage=stage, force=o.force, limit=o.limit,
                              include_all=o.include_all, dry_run=o.dry_run, replan=o.replan,
                              apply_semantic=o.apply_semantic,
                              redo=o.redo, section=o.section)


def _run_stages(job_id: str, stages: list[str], opts: RunOptions) -> None:
    """Worker thread: runs the stages in order, stops at the first failure."""
    p = Project.open(SETTINGS.jobs_dir / job_id)
    log = _Tee(p.path("logs", "run.log"))
    st = STATE[job_id]
    try:
        with contextlib.redirect_stdout(log):
            for stage in stages:
                st.update(state="running", stage=stage)
                print(f"\n=== {stage} ({time.strftime('%H:%M:%S')}) ===")
                try:
                    code = cli.cmd_run(_namespace(job_id, stage, opts))
                except Exception as e:                      # already recorded in manifest by run_stage
                    print(f"FAILED: {type(e).__name__}: {e}")
                    st.update(state="failed", error=f"{stage}: {type(e).__name__}: {e}")
                    return
                if code:
                    st.update(state="failed", error=f"{stage}: returned code {code}")
                    return
            st.update(state="done", stage=None, error=None)
    finally:
        st["finished_at"] = time.time()
        try:
            log.close()
        finally:
            RUN_LOCK.release()          # always free the lock, or every later run gets a 409


def _start(job_id: str, stages: list[str], opts: RunOptions) -> dict:
    if not RUN_LOCK.acquire(blocking=False):
        busy = next((j for j, s in STATE.items() if s.get("state") == "running"), "another job")
        raise HTTPException(409, f"A run is already in progress ({busy}). Wait for it to finish.")
    STATE[job_id] = {"state": "running", "stage": stages[0], "stages": stages,
                     "started_at": time.time(), "error": None}
    threading.Thread(target=_run_stages, args=(job_id, stages, opts), daemon=True).start()
    return {"job_id": job_id, "started": stages}


# ------------------------------------------------------------------------ jobs
@app.get("/health")
def health_check() -> dict:
    """Same checks as `python cli.py check`."""
    checks = {"llm": health.check_ollama, "embeddings": health.check_embeddings,
              "qdrant": health.check_qdrant, "bm25": health.check_bm25,
              "pdf_parser": health.check_parser}
    out = {}
    for name, fn in checks.items():
        ok, msg = fn()
        out[name] = {"ok": ok, "message": msg}
    out["all_ok"] = all(v["ok"] for v in out.values())
    return out

_LLM_CACHE: dict = {}


@app.get("/llm")
def llm_status() -> dict:
    """Which model is live. Asks the model server for its model list only (no chat call), so it is fast
    and does not use the GPU. The page shows it in the header badge. Cached for 10 seconds."""
    now = time.time()
    if now - _LLM_CACHE.get("t", 0) < 10:
        return _LLM_CACHE["v"]
    cfg = SETTINGS.llm
    vllm = cfg.backend == "vllm"
    headers = dict(getattr(cfg, "extra_headers", {}) or {})
    if getattr(cfg, "api_key", None):
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    out = {"backend": "vLLM" if vllm else "Ollama", "model": cfg.model, "online": False, "served": [], "error": None}
    try:
        req = urllib.request.Request(cfg.base_url + ("/v1/models" if vllm else "/api/tags"), headers=headers)
        with urllib.request.urlopen(req, timeout=4) as r:
            d = json.loads(r.read().decode())
        out["served"] = [m["id"] for m in d.get("data", [])] if vllm else [m["name"] for m in d.get("models", [])]
        out["online"] = any(n == cfg.model or n == cfg.model + ":latest" for n in out["served"])
        if not out["online"]:
            out["error"] = "the model server is up but does not serve " + cfg.model
    except Exception as e:
        out["error"] = str(e)[:150]
    _LLM_CACHE.update(t=now, v=out)
    return out


@app.get("/logo.png")
def logo_png():
    """Header logo, read from <project folder>/data/logo.png."""
    f = Path(SETTINGS.jobs_dir).parent / "logo.png"          # jobs_dir is <project>/data/jobs
    if not f.exists():
        raise HTTPException(404, "data/logo.png not found")
    return FileResponse(f, media_type="image/png", headers={"Cache-Control": "no-cache"})

def create_job_from_pdf_path(pdf_path: str | Path, name: str | None = None,
                             filename: str | None = None) -> dict:
    """New job (folder + manifest.json) from an RFP already on disk. The source file is not changed.
    filename: the name the job should record, if different from the file's name on disk."""
    src = Path(pdf_path)
    if not src.is_file():
        raise FileNotFoundError(f"No such file: {src}")
    fname = Path(filename or src.name).name
    if Path(fname).suffix.lower() not in {".pdf", ".docx"}:
        raise ValueError("Only .pdf and .docx RFPs are supported")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / fname
        shutil.copyfile(src, dest)
        p = Project.create(dest, name=name)
    return {"job_id": p.job_id, "next_stage": p.manifest.next_stage()}


@app.post("/jobs")
def create_job(request: Request, rfp: UploadFile = File(...), name: str | None = Form(None)) -> dict:
    if request.scope.get("root_path"):          # under the gateway, only eligible Stage 1 RFPs get in
        raise HTTPException(403, "Upload and evaluate the RFP in Stage 1 (/stage1/) first.")
    fname = Path(rfp.filename or "rfp.pdf").name
    if Path(fname).suffix.lower() not in {".pdf", ".docx"}:
        raise HTTPException(400, "Only .pdf and .docx RFPs are supported")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / fname
        dest.write_bytes(rfp.file.read())
        p = Project.create(dest, name=name)
    return {"job_id": p.job_id, "next_stage": p.manifest.next_stage()}


@app.get("/jobs")
def list_jobs() -> list[str]:
    return Project.list_jobs()


@app.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict:
    p = get_project(job_id)
    m = p.manifest.data
    return {"job_id": job_id, "rfp": m["rfp"]["file_name"], "stages": m["stages"],
            "next_stage": p.manifest.next_stage(), "run": STATE.get(job_id, {"state": "idle"}),
            "artifacts": m["artifacts"], "updated_at": m["updated_at"]}


@app.post("/jobs/{job_id}/run/{stage}")
def run_stage(job_id: str, stage: str, opts: RunOptions | None = None) -> dict:
    get_project(job_id)
    if stage not in RUNNABLE:
        raise HTTPException(400, f"Unknown stage '{stage}'. Use one of {RUNNABLE}")
    return _start(job_id, [stage], opts or RunOptions())


@app.post("/jobs/{job_id}/pipeline")
def run_pipeline(job_id: str, opts: RunOptions | None = None,
                 from_stage: str | None = None) -> dict:
    """All stages in order; finished ones are skipped. Needs the Colab tunnel for requirements
    and generate. Use from_stage to start later (e.g. 'generate')."""
    get_project(job_id)
    stages = RUNNABLE
    if from_stage:
        if from_stage not in RUNNABLE:
            raise HTTPException(400, f"Unknown stage '{from_stage}'")
        stages = RUNNABLE[RUNNABLE.index(from_stage):]
    return _start(job_id, stages, opts or RunOptions())


@app.get("/jobs/{job_id}/log")
def job_log(job_id: str, tail: int = 80) -> dict:
    p = get_project(job_id)
    f = p.path("logs", "run.log")
    lines = f.read_text(encoding="utf-8", errors="replace").splitlines() if f.exists() else []
    return {"run": STATE.get(job_id, {"state": "idle"}), "lines": lines[-max(tail, 1):]}


# ----------------------------------------------------------------------- results
@app.get("/jobs/{job_id}/requirements")
def requirements(job_id: str, priority: str | None = None, category: str | None = None,
                 flagged: bool = False) -> dict:
    p = get_project(job_id)
    f = p.path("requirements", "requirements.json")
    if not f.exists():
        raise HTTPException(404, "Requirements not extracted yet (run the 'requirements' stage)")
    data = json.loads(f.read_text(encoding="utf-8"))
    items = data["requirements"] if isinstance(data, dict) else data      # file may be {"requirements": [...]} or a plain list
    total = len(items)
    if priority:
        items = [r for r in items if r.get("priority") == priority]
    if category:
        items = [r for r in items if r.get("category") == category]
    if flagged:
        items = [r for r in items if r.get("flags")]
    return {"count": len(items), "total": total, "requirements": items}


@app.get("/jobs/{job_id}/mapping")
def get_mapping(job_id: str) -> dict:
    p = get_project(job_id)
    f = p.path("proposal", "mapping.json")
    if not f.exists():
        raise HTTPException(404, "No mapping yet: run generate with dry_run=true first")
    return json.loads(f.read_text(encoding="utf-8"))


@app.put("/jobs/{job_id}/mapping")
def put_mapping(job_id: str, mapping: dict) -> dict:
    """Replace mapping.json after you moved requirements between subsections by hand."""
    p = get_project(job_id)
    if "subsections" not in mapping or not isinstance(mapping["subsections"], dict):
        raise HTTPException(400, "mapping must contain a 'subsections' object")
    for key in ("unplaced", "commercial", "compliance", "excluded", "duplicates", "reasons"):
        mapping.setdefault(key, {} if key in ("duplicates", "reasons") else [])
    p.path("proposal").mkdir(parents=True, exist_ok=True)
    p.path("proposal", "mapping.json").write_text(
        json.dumps(mapping, indent=1, ensure_ascii=False), encoding="utf-8")
    return {"saved": True, "subsections": len(mapping["subsections"])}


@app.get("/jobs/{job_id}/proposal/{subsection}")
def get_subsection(job_id: str, subsection: str) -> dict:
    p = get_project(job_id)
    if not re.fullmatch(r"\d+\.\d+", subsection):
        raise HTTPException(400, "Subsection id looks like 3.6")
    f = p.path("proposal", f"{subsection}.json")
    if not f.exists():
        raise HTTPException(404, f"Subsection {subsection} not generated yet")
    return json.loads(f.read_text(encoding="utf-8"))


@app.get("/jobs/{job_id}/ledger")
def ledger(job_id: str, status: str | None = None) -> dict:
    p = get_project(job_id)
    f = p.path("proposal", "ledger.json")
    if not f.exists():
        raise HTTPException(404, "No ledger yet (run the 'generate' stage)")
    rows = json.loads(f.read_text(encoding="utf-8"))
    if status:
        rows = [r for r in rows if r["coverage_status"] == status]
    report = p.path("proposal", "report.json")
    return {"count": len(rows), "report": json.loads(report.read_text(encoding="utf-8"))
            if report.exists() else None, "rows": rows}


@app.get("/jobs/{job_id}/download/{name}")
def download(job_id: str, name: str) -> FileResponse:
    p = get_project(job_id)
    rel = DOWNLOADS.get(name)
    if not rel:
        raise HTTPException(404, f"Unknown file. Available: {sorted(DOWNLOADS)}")
    f = p.path(*rel.split("/"))
    if not f.exists():
        raise HTTPException(404, f"{name} has not been produced yet")
    return FileResponse(f, filename=name)


@app.get("/jobs/{job_id}/search")
def search(job_id: str, q: str, k: int = 5, mode: str = "hybrid", part: str | None = None) -> dict:
    """Test retrieval over the RFP index."""
    p = get_project(job_id)
    if mode not in ("hybrid", "dense", "bm25"):
        raise HTTPException(400, "mode must be hybrid, dense or bm25")
    if RUN_LOCK.locked():
        raise HTTPException(409, "Index is in use by a running stage; try again when it finishes")
    if not p.manifest.is_done("index"):
        raise HTTPException(409, "Index stage is not done yet")
    from rfp_sys.pipeline.retrieval import HybridRetriever
    with HybridRetriever(p) as r:
        hits = r.search(q, top_k=k, mode=mode, part=part)
    return {"count": len(hits), "hits": [
        {"chunk_id": h["chunk_id"], "source": h["source"], "rrf": h["rrf"],
         "dense_rank": h["dense_rank"], "bm25_rank": h["bm25_rank"], "text": h["text"]}
        for h in hits]}


# ------------------------------------------------------------------ live view
VIEW_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Live proposal</title>
<style>
body{font:15px/1.6 system-ui,Segoe UI,sans-serif;max-width:880px;margin:0 auto;padding:0 16px 80px;color:#222;background:#fff}
header{position:sticky;top:0;background:#fff;padding:12px 0 10px;border-bottom:1px solid #ddd;z-index:2}
h1{font-size:18px;margin:0 0 8px;font-weight:600}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input[type=text]{padding:6px 8px;border:1px solid #bbb;border-radius:6px;width:210px}
button{padding:6px 14px;border:1px solid #444;background:#222;color:#fff;border-radius:6px;cursor:pointer}
button:disabled{opacity:.45;cursor:default}
#status{margin-top:8px;font-size:13px;color:#555}
#status.run{color:#0a6}#status.fail{color:#b00}
section{margin-top:26px}
h2{font-size:16px;margin:0 0 6px;font-weight:600}
.badge{font-size:11px;font-weight:500;padding:2px 8px;border-radius:10px;background:#eee;color:#444;margin-left:8px;vertical-align:middle}
.badge.live{background:#d9f5e8;color:#075}
.p{margin:0 0 12px;padding:8px 12px;border-left:3px solid #ccc;background:#fafafa}
.p.new{border-left-color:#0a6;background:#f0fbf5}
.ref{display:block;font-size:11px;color:#888;margin-top:2px}
.flag{display:block;font-size:11px;color:#b00}
mark{background:#fff176;font-weight:600;padding:0 2px}
.note{font-size:12px;color:#777}
</style></head><body>
<header>
  <h1>Live proposal <span id="job" class="note"></span></h1>
  <div class="bar">
    <input id="sec" type="text" placeholder="subsections, e.g. 4.4, 5 (blank = all)">
    <label class="note"><input id="redo" type="checkbox"> redo</label>
    <label class="note"><input id="follow" type="checkbox" checked> follow</label>
    <button id="go">Generate</button>
  </div>
  <div id="status">Loading...</div>
</header>
<main id="root"></main>
<script>
const BASE = location.pathname.slice(0, location.pathname.lastIndexOf('/jobs/'));   // '' or '/stage2'
const job = location.pathname.slice(BASE.length).split('/')[2];
document.getElementById('job').textContent = job;
const S = {};            // sub id -> {title, paras, state, cov}
let fresh = new Set(), next = 0, running = false;
const root = document.getElementById('root'), st = document.getElementById('status');
const key = id => id.split('.').map(Number);
const cmp = (a, b) => { const x = key(a), y = key(b); return x[0] - y[0] || x[1] - y[1]; };
function ensure(id, title) { return S[id] = S[id] || {title: title || '', paras: [], state: '', cov: ''}; }
function para(p, isNew) {
  const d = document.createElement('div'); d.className = 'p' + (isNew ? ' new' : '');
  p.text.split(/(\[VENDOR TO CONFIRM[^\]]*\])/).forEach(t => {
    if (!t) return;
    if (t.startsWith('[VENDOR TO CONFIRM')) { const m = document.createElement('mark'); m.textContent = t; d.append(m); }
    else d.append(document.createTextNode(t));
  });
  if (p.refs) { const r = document.createElement('span'); r.className = 'ref'; r.textContent = p.refs; d.append(r); }
  (p.flags || []).forEach(f => { const e = document.createElement('span'); e.className = 'flag'; e.textContent = 'review: ' + f; d.append(e); });
  return d;
}
function render(scrollTo) {
  root.textContent = '';
  let last = null;
  Object.keys(S).sort(cmp).forEach(id => {
    const s = S[id]; if (!s.paras.length && !s.state) return;
    const sec = document.createElement('section'); sec.id = 's' + id;
    const h = document.createElement('h2'); h.textContent = id + '  ' + s.title;
    if (s.state) { const b = document.createElement('span'); b.className = 'badge' + (s.state.startsWith('writing') ? ' live' : ''); b.textContent = s.state; h.append(b); }
    sec.append(h);
    if (s.cov) { const c = document.createElement('div'); c.className = 'note'; c.textContent = s.cov; sec.append(c); }
    s.paras.forEach((p, i) => { const d = para(p, p._new); sec.append(d); if (p._new) last = d; });
    root.append(sec);
  });
  if (scrollTo && last && document.getElementById('follow').checked) last.scrollIntoView({behavior: 'smooth', block: 'center'});
}
function apply(e) {
  if (e.type === 'run_start') { fresh = new Set(); Object.values(S).forEach(s => s.paras.forEach(p => p._new = false)); }
  else if (e.type === 'subsection_cached') { const s = ensure(e.sub, e.title); s.state = 'cached'; }
  else if (e.type === 'subsection_start') { const s = ensure(e.sub, e.title); s.state = 'writing... (' + e.requirements + ' requirements)'; }
  else if (e.type === 'coverage') { const s = ensure(e.sub); s.cov = 'KB coverage: ' + Object.entries(e.counts).map(([k, v]) => v + ' ' + k.replace('_', ' ')).join(', '); }
  else if (e.type === 'paragraphs') {
    const s = ensure(e.sub, e.title);
    if (!fresh.has(e.sub)) { fresh.add(e.sub); s.paras = []; }
    e.paragraphs.forEach(p => { p._new = true; s.paras.push(p); });
    s.state = 'writing... batch ' + e.batch + '/' + e.batches;
  }
  else if (e.type === 'subsection_done') { const s = ensure(e.sub); s.state = e.status; }
}
async function poll() {
  try {
    const r = await (await fetch(`${BASE}/jobs/${job}/live?since=${next}`)).json();
    r.events.forEach(apply); next = r.next;
    const run = r.run || {}; running = run.state === 'running';
    document.getElementById('go').disabled = running;
    st.className = running ? 'run' : (run.state === 'failed' ? 'fail' : '');
    st.textContent = running ? 'Running: ' + (run.stage || '') + ' (new text appears as each batch finishes)'
      : run.state === 'failed' ? 'Failed: ' + (run.error || '') : run.state === 'done' ? 'Finished' : 'Idle';
    if (r.events.length) render(true);
  } catch (err) { st.textContent = 'Cannot reach the server'; }
}
async function init() {
  const saved = await (await fetch(`${BASE}/jobs/${job}/proposal`)).json();
  Object.entries(saved).forEach(([id, v]) => { const s = ensure(id, v.title); s.paras = v.paragraphs; s.state = v.status; });
  const all = await (await fetch(`${BASE}/jobs/${job}/live?since=0`)).json();
  let from = 0; all.events.forEach((e, i) => { if (e.type === 'run_start') from = i; });
  const mine = all.events.slice(from);
  if (all.run && all.run.state === 'running') mine.forEach(apply);
  next = all.next; render(false); await poll();
  setInterval(poll, 1500);
}
document.getElementById('go').onclick = async () => {
  const raw = document.getElementById('sec').value.split(',').map(x => x.trim()).filter(Boolean);
  const redo = document.getElementById('redo').checked;
  const r = await fetch(`${BASE}/jobs/${job}/run/generate`, {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({section: raw.length ? raw : null, redo: redo, force: redo})});
  if (!r.ok) { st.className = 'fail'; st.textContent = (await r.json()).detail || 'Could not start'; }
  else poll();
};
init();
</script></body></html>
"""


@app.get("/jobs/{job_id}/live")
def live(job_id: str, since: int = 0) -> dict:
    """Progress events written by generate (proposal/live.jsonl): events[since:], the next
    offset to ask for, and the run state. The /view page polls this every 1.5 s."""
    p = get_project(job_id)
    f = p.path("proposal", "live.jsonl")
    events: list[dict] = []
    total = 0
    if f.exists():
        lines = f.read_text(encoding="utf-8").split("\n")[:-1]     # last piece = unfinished line
        total = len(lines)
        for line in lines[max(since, 0):]:
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
    return {"next": total, "events": events, "run": STATE.get(job_id, {"state": "idle"})}


@app.get("/jobs/{job_id}/preview")
def preview(job_id: str) -> dict:
    """Text the model is writing right now (proposal/preview.json), for the live view: {sub, items:[{key, text}]}.
    Empty when nothing is being written. The page polls this several times a second."""
    p = get_project(job_id)
    f = p.path("proposal", "preview.json")
    empty = {"sub": None, "items": []}
    if not f.exists() or STATE.get(job_id, {}).get("state") != "running":
        return empty
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("items"), list) else empty
    except (OSError, ValueError):                       # caught while it was being rewritten: show nothing this time
        return empty


@app.get("/jobs/{job_id}/proposal")
def proposal_all(job_id: str) -> dict:
    """Every generated subsection saved so far: {id: {title, status, paragraphs}}."""
    p = get_project(job_id)
    out = {}
    for f in p.path("proposal").glob("[0-9]*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        out[f.stem] = {"title": d["title"], "status": d["status"], "paragraphs": d["paragraphs"]}
    return out


DESIGN_PLACEHOLDER = ("[VENDOR TO CONFIRM: Design samples (user-interface mock-ups / screen designs) have not "
                      "been supplied. SCS to insert approved design samples for this solution here.]")


@app.get("/jobs/{job_id}/outline")
def outline(job_id: str) -> dict:
    """Every heading of the proposal with what it holds right now: the approved SCS text that the
    rules select for THIS RFP (fixed text always; conditional text only if the RFP mentions it),
    approved text held back until you confirm it, and the generated paragraphs. `saved` is true once
    the subsection has been processed. Before the RFP is chunked no conditional text is selected."""
    p = get_project(job_id)
    structure = kb.load_structure()
    blocks = kb.load_map() if kb.map_path().exists() else []
    corpus = kb.rfp_corpus(p)
    try:
        included, skipped = kb.select_blocks(blocks, corpus)
    except Exception:                                   # a source DOCX moved or changed: show nothing, not a 500
        included, skipped = [], []
    saved = {}
    for f in p.path("proposal").glob("[0-9]*.json"):
        saved[f.stem] = json.loads(f.read_text(encoding="utf-8"))

    def approved(target: str) -> list[dict]:
        out = []
        for b in included:
            if b["target"] == target:
                out += kb.block_items(b)
        return out

    def held(target: str) -> list[dict]:
        return [{"id": b["id"], "text": b["preview"], "note": b.get("note", "")}
                for b in skipped if b["target"] == target and b["why"].startswith("held back")]

    def unused(target: str) -> int:
        return sum(1 for b in skipped if b["target"] == target and not b["why"].startswith("held back"))

    sections = []
    for s in structure["sections"]:
        subs = []
        for sub in s["subsections"]:
            d = saved.get(sub["id"])
            subs.append({"id": sub["id"], "title": sub["title"], "saved": d is not None,
                         "status": d["status"] if d else "pending", "kb": approved(sub["id"]),
                         "held": held(sub["id"]), "unused": unused(sub["id"]),
                         "paragraphs": d["paragraphs"] if d else []})
        sections.append({"id": s["id"], "title": s["title"], "manual": bool(s.get("manual")),
                         "placeholder": (s.get("placeholder") or DESIGN_PLACEHOLDER) if s.get("manual") else "",
                         "kb": approved(s["id"]), "subsections": subs})
    return {"job_id": job_id, "rfp_read": bool(corpus), "sections": sections}


@app.get("/jobs/{job_id}/validation")
def validation(job_id: str) -> dict:
    """validation/validation_report.json of the last assemble (coverage, placeholders, held-back text)."""
    p = get_project(job_id)
    f = p.path("validation", "validation_report.json")
    if not f.exists():
        raise HTTPException(404, "No validation report yet (run the 'assemble' stage)")
    return json.loads(f.read_text(encoding="utf-8"))


@app.get("/jobs/{job_id}/view", response_class=HTMLResponse)
def view(job_id: str) -> str:
    """Open this in a browser: start generation and read each paragraph as it is written."""
    get_project(job_id)
    return VIEW_HTML


# --------------------------------------------------------------- knowledge base
@app.get("/kb")
def kb_map(rebuild: bool = False) -> dict:
    """The approved SCS segments (kb_map.json): where each goes and its rule. The map is built from the
    DOCX files and kb_rules.yaml; rebuild=true re-reads them."""
    blocks = kb.build_map() if rebuild or not kb.map_path().exists() else kb.load_map()
    return {"count": len(blocks),
            "unmapped": [b["id"] for b in blocks if not b["target"]],
            "warnings": kb.map_warnings(),
            "blocks": [{**{k: b[k] for k in ("id", "doc", "unit", "target", "category", "when", "confirm",
                                            "confirmed", "position", "note", "preview", "stats")}}
                       for b in blocks]}


@app.get("/kb/rules")
def kb_rules_get() -> dict:
    f = kb.rules_path()
    return {"path": str(f), "text": f.read_text(encoding="utf-8") if f.exists() else ""}


class RulesBody(BaseModel):
    text: str


@app.put("/kb/rules")
def kb_rules_put(body: RulesBody) -> dict:
    """Save kb_rules.yaml (checked as YAML first, old file kept as .bak) and rebuild kb_map.json.
    This is how a target, a condition or `confirmed: true` is changed: the map itself is generated."""
    try:
        data = yaml.safe_load(body.text) or {}
    except yaml.YAMLError as e:
        raise HTTPException(400, f"Not valid YAML: {e}")
    if not isinstance(data.get("units"), dict):
        raise HTTPException(400, "kb_rules.yaml needs a top-level 'units:' mapping")
    f = kb.rules_path()
    if f.exists():
        f.with_suffix(".yaml.bak").write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    f.write_text(body.text, encoding="utf-8")
    blocks = kb.build_map()
    kb.export_csv(blocks)
    return {"saved": True, "segments": len(blocks), "warnings": kb.map_warnings(),
            "unmapped": [b["id"] for b in blocks if not b["target"]]}


@app.get("/kb/paragraph-map")
def kb_paragraph_map() -> FileResponse:
    """kb_paragraph_map.csv: every approved paragraph with its ID, source, heading, subsection,
    category, condition and whether you must confirm it."""
    blocks = kb.build_map() if not kb.map_path().exists() else kb.load_map()
    return FileResponse(kb.export_csv(blocks), filename="kb_paragraph_map.csv")


@app.post("/kb/preview")
def kb_preview() -> dict:
    """Assemble kb_preview.docx with EVERY approved segment (conditions ignored) and check each is
    identical to its source DOCX."""
    blocks = kb.build_map()
    if not blocks:
        raise HTTPException(404, f"No .docx files in {SETTINGS.kb_dir}")
    out = Path(SETTINGS.kb_dir) / "kb_preview.docx"
    res = kb.assemble(out, blocks, include_all=True, fill_pages=False)
    chk = kb.verify(out, res["placed"])
    bad = [r for r in chk if r["status"] != "ok"]
    kb.export_csv(blocks)
    return {"blocks": len(chk), "identical": len(chk) - len(bad), "problems": bad,
            "warnings": res["warnings"] + kb.map_warnings(), "preview": str(out)}


@app.get("/api")
def api_info(request: Request) -> dict:
    return {"stages": STAGES, "runnable": RUNNABLE, "docs": request.scope.get("root_path", "") + "/docs"}


_NO_CACHE = {"Cache-Control": "no-cache"}      # the browser re-checks the file each time, so an updated page is never stale


def _asset(name: str) -> Path:
    """frontend.html, style.css and script.js sit next to this file."""
    return Path(__file__).with_name(name)


@app.get("/", response_class=HTMLResponse)
def frontend() -> HTMLResponse:
    """The web app: upload an RFP, press Generate, watch the proposal fill in."""
    html = _asset("frontend.html").read_text(encoding="utf-8")
    for name in ("style.css", "script.js"):       # version each link by the file's time: a changed file always loads fresh
        f = _asset(name)
        v = int(f.stat().st_mtime) if f.exists() else 0
        html = html.replace(f'"{name}"', f'"{name}?v={v}"')      # relative, so it works under /stage2/
    return HTMLResponse(html, headers=_NO_CACHE)


@app.get("/style.css")
def frontend_css() -> FileResponse:
    return FileResponse(_asset("style.css"), media_type="text/css", headers=_NO_CACHE)


@app.get("/script.js")
def frontend_js() -> FileResponse:
    return FileResponse(_asset("script.js"), media_type="text/javascript", headers=_NO_CACHE)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("rfp_sys.api.main:app", host="127.0.0.1", port=8000, reload=False)