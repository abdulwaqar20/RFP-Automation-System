"""FastAPI backend: upload an RFP, follow its processing, read the findings, answer the questions, get a verdict.
It also serves the React frontend built into frontend/dist (cd frontend && npm install && npm run build).

Run:  python -m app            (http://127.0.0.1:8000)
Or mounted at /stage1 by gateway.py, which can hand an eligible RFP over to Stage 2 (/stage2).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from rfp_pipeline.report import render

from . import service
from .jobs import Jobs
from .store import Store

MAX_UPLOAD_MB = 150
# Verdicts (from service.questions_view) that may go on to Stage 2. Anything else is blocked.
ELIGIBLE_VERDICTS = {"eligible"}
STAGE2_PREFIX = "/stage2"
FRONTEND_DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
NOT_BUILT = """<!doctype html><html><head><meta charset="utf-8"><title>RFP Evaluation</title></head>
<body style="font-family:system-ui;max-width:640px;margin:60px auto;line-height:1.5">
<h1>RFP Evaluation</h1><p>The web page has not been built yet. In the project folder run:</p>
<pre>cd frontend
npm install
npm run build</pre><p>then reload this page. The API is running at <code>/api</code>.</p></body></html>"""
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def is_eligible(evaluation: dict) -> bool:
    # no questions means nothing was evaluated; evaluate() would still say "eligible"
    return (evaluation.get("total_questions") or 0) > 0 and str(evaluation.get("verdict") or "").strip().lower() in ELIGIBLE_VERDICTS


def create_app(data_dir: str | None = None) -> FastAPI:
    store = Store(data_dir)
    jobs = Jobs(store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        resumed = jobs.resume_unfinished()
        if resumed:
            logging.getLogger("rfp").info("Resumed %d unfinished job(s)", resumed)
        yield
        jobs.shutdown()

    app = FastAPI(title="RFP Evaluation Pipeline", lifespan=lifespan)
    app.state.store, app.state.jobs = store, jobs

    def rfp_or_404(rfp_id: str) -> dict:
        rfp = store.get_rfp(rfp_id)
        if rfp is None:
            raise HTTPException(404, "RFP not found")
        return rfp

    def ready_or_409(rfp_id: str) -> dict:
        rfp = rfp_or_404(rfp_id)
        if rfp["status"] != "ready":
            raise HTTPException(409, f"RFP is not ready yet (status: {rfp['status']})")
        return rfp

    def stage2_job_id(rfp_id: str) -> str | None:
        """The Stage 2 job made from this RFP (saved by the handoff); None if there is none or it was deleted."""
        try:
            job_id = json.loads((store.folder(rfp_id) / "stage2.json").read_text(encoding="utf-8"))["job_id"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        try:
            from rfp_sys.config import SETTINGS
            if not (Path(SETTINGS.jobs_dir) / job_id).is_dir():
                return None
        except Exception:  # Stage 2 not importable: trust the saved id
            pass
        return job_id

    def summary(rfp: dict) -> dict:
        out = dict(rfp)
        out["stage2_job_id"] = stage2_job_id(rfp["id"])
        result = store.load_json(rfp["id"], "result.json") if rfp["status"] == "ready" else None
        if result:
            facts = {f["data"]["key"]: f for f in result["findings"] if "key" in f["data"]}
            out["title"] = facts.get("subject", {}).get("summary")
            out["reference"] = facts.get("contract_id", {}).get("data", {}).get("value")
            out["deadline"] = facts.get("submission_deadline", {}).get("data", {}).get("value")
            out["profile"] = result["profile"]
            out["page_count"] = result["document"]["page_count"]
            out["conflicts"] = sum(1 for f in result["findings"] if any(fl.startswith("conflict") for fl in f["flags"]))
            ev = service.questions_view(store, rfp["id"])["evaluation"]
            out.update(verdict=ev["verdict"], answered=ev["answered"], total_questions=ev["total_questions"], score=ev.get("score"))
        out["stage2_eligible"] = bool(result) and is_eligible(ev)
        return out

    # ---- RFPs ----------------------------------------------------------------------------------------------
    @app.post("/api/rfps", status_code=201)
    async def upload(file: UploadFile = File(...), ocr: bool = Form(True)):
        data = await file.read()
        if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(413, f"File is larger than {MAX_UPLOAD_MB} MB")
        if not data.startswith(b"%PDF"):
            raise HTTPException(415, "Only PDF files are accepted")
        sha = hashlib.sha256(data).hexdigest()
        name = Path(file.filename or "rfp.pdf").name
        rfp_id = store.create_rfp(name, sha, ocr)
        (store.folder(rfp_id) / "original.pdf").write_bytes(data)
        jobs.submit(rfp_id)
        return summary(store.get_rfp(rfp_id))

    @app.get("/api/rfps")
    def list_rfps():
        return [summary(r) for r in store.list_rfps()]

    @app.get("/api/rfps/{rfp_id}")
    def get_rfp(rfp_id: str):
        return summary(rfp_or_404(rfp_id))

    @app.delete("/api/rfps/{rfp_id}", status_code=204)
    def delete_rfp(rfp_id: str):
        rfp = rfp_or_404(rfp_id)
        if rfp["status"] == "processing":
            raise HTTPException(409, "Wait until processing has finished")
        store.delete_rfp(rfp_id)

    @app.post("/api/rfps/{rfp_id}/retry", status_code=202)
    def retry(rfp_id: str):
        rfp = rfp_or_404(rfp_id)
        if rfp["status"] != "failed":
            raise HTTPException(409, "Only failed RFPs can be retried")
        store.update_rfp(rfp_id, status="queued", stage="Waiting to start", error=None)
        jobs.submit(rfp_id)
        return summary(store.get_rfp(rfp_id))

    @app.get("/api/rfps/{rfp_id}/result")
    def result(rfp_id: str):
        ready_or_409(rfp_id)
        return store.load_json(rfp_id, "result.json")

    @app.get("/api/rfps/{rfp_id}/report", response_class=PlainTextResponse)
    def report(rfp_id: str):
        ready_or_409(rfp_id)
        return PlainTextResponse(render(store.load_json(rfp_id, "result.json")), media_type="text/markdown")

    @app.get("/api/rfps/{rfp_id}/pdf")
    def pdf(rfp_id: str):
        rfp = rfp_or_404(rfp_id)
        return FileResponse(store.folder(rfp_id) / "original.pdf", media_type="application/pdf",
                            content_disposition_type="inline", filename=rfp["filename"])

    # ---- questions & answers ----------------------------------------------------------------------------------
    @app.get("/api/rfps/{rfp_id}/questions")
    def questions(rfp_id: str):
        ready_or_409(rfp_id)
        return service.questions_view(store, rfp_id)

    @app.put("/api/rfps/{rfp_id}/answers/{qid}")
    def answer(rfp_id: str, qid: str, body: dict):
        ready_or_409(rfp_id)
        try:
            return service.save_answer(store, rfp_id, qid, body)
        except KeyError:
            raise HTTPException(404, "Question not found") from None
        except service.AnswerError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.put("/api/rfps/{rfp_id}/decisions/{qid}")
    def decision(rfp_id: str, qid: str, body: dict):
        """A reviewer's minimum for a question whose threshold the RFP leaves unclear."""
        ready_or_409(rfp_id)
        try:
            return service.save_decision(store, rfp_id, qid, body)
        except KeyError:
            raise HTTPException(404, "Question not found") from None
        except service.AnswerError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/rfps/{rfp_id}/answers/{qid}/history")
    def history(rfp_id: str, qid: str):
        rfp_or_404(rfp_id)
        return store.answer_history(rfp_id, qid)

    @app.post("/api/rfps/{rfp_id}/profile")
    def to_profile(rfp_id: str):
        ready_or_409(rfp_id)
        return {"saved": service.save_to_profile(store, rfp_id)}

    # ---- handoff to Stage 2 ---------------------------------------------------------------------------------
    @app.post("/api/tenders/{tender_id}/handoff")
    def handoff(tender_id: str):
        """Create a Stage 2 job from this RFP's PDF. Allowed only when the evaluation verdict is eligible."""
        rfp = rfp_or_404(tender_id)
        if rfp["status"] != "ready" or not is_eligible(service.questions_view(store, tender_id)["evaluation"]):
            raise HTTPException(400, "RFP evaluation is not eligible for Stage 2.")
        existing = stage2_job_id(tender_id)      # one Stage 2 job per RFP: clicking again reuses it
        if existing:
            return {"job_id": existing, "redirect_url": f"{STAGE2_PREFIX}/?job={existing}"}
        pdf_file = store.folder(tender_id) / "original.pdf"
        if not pdf_file.is_file():
            raise HTTPException(404, "The uploaded PDF is missing")
        try:
            # imported here so that Stage 1 still runs on its own
            from rfp_sys.api.main import create_job_from_pdf_path
            job = create_job_from_pdf_path(pdf_file, filename=rfp["filename"])
        except Exception as exc:
            logging.getLogger("rfp").exception("Handoff of %s failed", tender_id)
            raise HTTPException(500, f"Could not create the Stage 2 job: {exc}") from None
        (store.folder(tender_id) / "stage2.json").write_text(json.dumps({"job_id": job["job_id"]}), encoding="utf-8")
        return {"job_id": job["job_id"], "redirect_url": f"{STAGE2_PREFIX}/?job={job['job_id']}"}

    @app.get("/api/tenders/{tender_id}/stage2")
    def stage2_status(tender_id: str):
        """Where this RFP's Stage 2 job stands: not_started | in_progress | running | failed | finished."""
        rfp_or_404(tender_id)
        job_id = stage2_job_id(tender_id)
        if not job_id:
            return {"job_id": None}
        out = {"job_id": job_id, "url": f"{STAGE2_PREFIX}/?job={job_id}", "state": "unknown", "download_url": None}
        try:
            from rfp_sys.api import main as stage2
            info = stage2.job_status(job_id)
        except Exception:
            return out
        run = (info.get("run") or {}).get("state", "idle")
        stages = info.get("stages") or {}
        done = lambda name: (stages.get(name) or {}).get("status") == "done"
        if run == "running":
            out["state"] = "running"
        elif run == "failed":
            out["state"] = "failed"
        elif done("assemble"):
            out["state"] = "finished"
            out["download_url"] = f"{STAGE2_PREFIX}/jobs/{job_id}/download/proposal_draft.docx"
        elif any((v or {}).get("status") == "done" for v in stages.values()):
            out["state"] = "in_progress"
        else:
            out["state"] = "not_started"
        return out

    # ---- company profile ------------------------------------------------------------------------------------
    @app.get("/api/profile")
    def get_profile():
        return store.profile()

    @app.delete("/api/profile/{key:path}", status_code=204)
    def delete_profile(key: str):
        store.delete_profile(key)

    # ---- web page (React build in frontend/dist) ----------------------------------------------------------------
    @app.get("/{full_path:path}", include_in_schema=False)
    def frontend(full_path: str, request: Request):
        """Files of the built frontend; any other path gets index.html (the page does its own routing).
        Vite names assets by content hash, so they can be cached for good; index.html must be rechecked on every
        load, or an update keeps running the old script."""
        if full_path.startswith("api/"):
            raise HTTPException(404, "Not found")
        index = FRONTEND_DIST / "index.html"
        if not index.is_file():
            return HTMLResponse(NOT_BUILT)
        target = (FRONTEND_DIST / full_path).resolve()
        if full_path and target != index and target.is_file() and target.is_relative_to(FRONTEND_DIST):
            cache = "public, max-age=31536000, immutable" if full_path.startswith("assets/") else "no-cache"
            return FileResponse(target, headers={"Cache-Control": cache})
        html = index.read_text(encoding="utf-8")
        root = request.scope.get("root_path", "").rstrip("/")
        if root:  # point "/assets/..." links at the mount prefix, unless the build already did
            done = re.escape(root.lstrip("/") + "/")
            html = re.sub(rf'\b(src|href)="/(?!/|{done})', rf'\1="{root}/', html)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()