"""Background processing: one RFP at a time (OCR already uses every CPU core, so parallel jobs would only slow each
other down). Jobs left unfinished by a restart are queued again on startup; OCR results are cached, so a resumed
job continues quickly instead of starting over (plan.md §2.2)."""
from __future__ import annotations

import logging
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from rfp_pipeline.llm import LlmClient, load_config, review_questions
from rfp_pipeline.pipeline import run
from rfp_pipeline.questions import build_questions

from .store import Store

log = logging.getLogger("rfp.jobs")


class Jobs:
    def __init__(self, store: Store):
        self.store = store
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rfp-job")

    def submit(self, rfp_id: str) -> None:
        self.pool.submit(self._process, rfp_id)

    def resume_unfinished(self) -> int:
        pending = self.store.unfinished()
        for r in pending:
            self.store.update_rfp(r["id"], status="queued", stage="Waiting to start (resumed after restart)")
            self.submit(r["id"])
        return len(pending)

    def _process(self, rfp_id: str) -> None:
        rfp = self.store.get_rfp(rfp_id)
        if rfp is None:
            return  # deleted while queued
        last = [0.0]

        def progress(stage: str, done: int, total: int, note: str = "") -> None:
            if time.monotonic() - last[0] < 1 and done not in (0, total):
                return  # at most one database write per second
            last[0] = time.monotonic()
            self.store.update_rfp(rfp_id, stage=stage, done=done, total=total, note=note)

        self.store.update_rfp(rfp_id, status="processing", stage="Starting", error=None)
        try:
            result = run(self.store.folder(rfp_id) / "original.pdf", ocr=bool(rfp["ocr"]), progress=progress)
            progress("Writing questions", 0, 1)
            questions = build_questions(result)
            result["processing"]["llm"] = self._llm_review(questions, result, progress)
            self.store.save_json(rfp_id, "result.json", result)
            self.store.save_json(rfp_id, "questions.json", questions)
            self.store.update_rfp(rfp_id, status="ready", stage="Done", done=1, total=1, note="")
            log.info("RFP %s ready: %d findings, %d questions", rfp_id, len(result["findings"]), len(questions))
        except Exception as exc:  # the job must never die silently
            log.error("RFP %s failed:\n%s", rfp_id, traceback.format_exc())
            self.store.update_rfp(rfp_id, status="failed", stage="Failed", error=f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _llm_review(questions: list[dict], result: dict, progress) -> dict:
        """Optional AI check of the questions. Read from .env on every job, so a new Colab link needs no restart.
        Any problem only skips the step: the template questions are complete on their own."""
        cfg = load_config()
        if cfg is None:
            return {"skipped": "no LLM configured (set LLM_BASE_URL in .env)"}
        try:
            client = LlmClient(cfg)
            if not client.available():
                return {"skipped": f"LLM worker not reachable at {cfg.base_url}"}
            return review_questions(questions, result, client, progress)
        except Exception as exc:
            log.warning("LLM review skipped: %s", exc)
            return {"skipped": f"LLM review failed: {type(exc).__name__}: {exc}"}

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)
