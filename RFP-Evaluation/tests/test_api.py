"""The web API end to end: upload -> background processing -> questions -> answers -> verdict -> profile.

Uses a temporary data folder. The full flow runs on the CDNS RFP (skipped if absent); input checks use a tiny PDF
made on the fly.
"""
import os
import shutil
import tempfile
import time
import unittest

import pymupdf
from fastapi.testclient import TestClient

from app.main import create_app

from .test_cdns_rfp import PDF


def tiny_pdf(text="Request for Proposal. Bidders must be registered with FBR.") -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


class ApiTest(unittest.TestCase):
    def setUp(self):
        self._llm = os.environ.get("LLM_BASE_URL")
        os.environ["LLM_BASE_URL"] = ""   # never call a real model from tests, even if .env configures one
        self.addCleanup(lambda: os.environ.pop("LLM_BASE_URL") if self._llm is None
                        else os.environ.__setitem__("LLM_BASE_URL", self._llm))
        self.tmp = tempfile.mkdtemp()
        self.client = TestClient(create_app(self.tmp))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def upload(self, data: bytes, name="rfp.pdf", ocr="false"):
        return self.client.post("/api/rfps", files={"file": (name, data, "application/pdf")}, data={"ocr": ocr})

    def wait_ready(self, rfp_id, timeout=120):
        end = time.time() + timeout
        while time.time() < end:
            r = self.client.get(f"/api/rfps/{rfp_id}").json()
            if r["status"] in ("ready", "failed"):
                return r
            time.sleep(0.3)
        self.fail("processing timed out")

    def test_rejects_non_pdf(self):
        r = self.client.post("/api/rfps", files={"file": ("x.pdf", b"hello", "application/pdf")})
        self.assertEqual(r.status_code, 415)

    def test_unknown_rfp(self):
        self.assertEqual(self.client.get("/api/rfps/nope").status_code, 404)

    def test_small_pdf_processes_and_page_loads(self):
        r = self.upload(tiny_pdf())
        self.assertEqual(r.status_code, 201)
        done = self.wait_ready(r.json()["id"])
        self.assertEqual(done["status"], "ready", done.get("error"))
        q = self.client.get(f"/api/rfps/{done['id']}/questions").json()
        self.assertEqual(q["evaluation"]["verdict"], "needs_review")   # no eligibility criteria in a 1-line PDF
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("RFP Evaluation", page.text)                       # built app, or the "not built" help page
        self.assertEqual(self.client.get("/tender/x/questions").status_code, 200)   # page routes fall back to it
        self.assertEqual(self.client.get("/api/nope").status_code, 404)  # unknown API paths are not swallowed
        self.assertNotIn("create_app", self.client.get("/%2e%2e/app/main.py").text)   # no files outside dist
        listed = self.client.get("/api/rfps").json()[0]
        self.assertEqual(listed["verdict"], "needs_review")
        self.assertEqual(listed["total_questions"], 0)
        self.assertEqual(self.client.get(f"/api/rfps/{done['id']}/pdf").headers["content-type"], "application/pdf")
        self.assertEqual(self.client.delete(f"/api/rfps/{done['id']}").status_code, 204)
        self.assertEqual(self.client.get(f"/api/rfps/{done['id']}").status_code, 404)

    @unittest.skipUnless(PDF.is_file(), f"CDNS RFP not found at {PDF}")
    def test_full_flow_on_cdns(self):
        data = PDF.read_bytes()
        rfp = self.wait_ready(self.upload(data, PDF.name).json()["id"])
        self.assertEqual(rfp["status"], "ready", rfp.get("error"))
        self.assertEqual(rfp["reference"], "P81748")
        self.assertEqual(rfp["deadline"], "2026-10-06T11:00")
        self.assertEqual(rfp["conflicts"], 1)
        rid = rfp["id"]

        view = self.client.get(f"/api/rfps/{rid}/questions").json()
        qs = {q["text"]: q for q in view["questions"]}
        staff = next(q for t, q in qs.items() if t.startswith("How many full-time staff"))
        turnover = next(q for t, q in qs.items() if "turnover" in t)

        # validation
        bad = self.client.put(f"/api/rfps/{rid}/answers/{staff['qid']}", json={"option": "value", "value": "lots"})
        self.assertEqual(bad.status_code, 422)
        bad = self.client.put(f"/api/rfps/{rid}/answers/{staff['qid']}", json={"option": "maybe"})
        self.assertEqual(bad.status_code, 422)

        # answering changes the verdict
        ev = self.client.put(f"/api/rfps/{rid}/answers/{staff['qid']}", json={"option": "value", "value": "12"}).json()
        self.assertEqual(ev["verdict"], "not_eligible")
        ev = self.client.put(f"/api/rfps/{rid}/answers/{staff['qid']}", json={"option": "value", "value": "30"}).json()
        self.assertNotEqual(ev["verdict"], "not_eligible")
        self.assertEqual(ev["results"][staff["qid"]]["points"], {"min": 7, "max": 7})
        values = {"FY 2023-24": "100,000,000", "FY 2024-25": "100000000", "FY 2025-26": "110000000"}
        ev = self.client.put(f"/api/rfps/{rid}/answers/{turnover['qid']}",
                             json={"option": "value", "values": values}).json()
        self.assertEqual(ev["results"][turnover["qid"]]["status"], "met")
        history = self.client.get(f"/api/rfps/{rid}/answers/{staff['qid']}/history").json()
        self.assertEqual([h["answer"]["value"] for h in history], [12, 30])   # full audit trail

        # profile: save, then a second upload of a tender gets the answers suggested
        self.assertEqual(self.client.post(f"/api/rfps/{rid}/profile").json()["saved"], 2)
        profile = self.client.get("/api/profile").json()
        self.assertEqual(profile["ai-related turnover:by_fy"]["value"]["FY 2025-26"], 110e6)
        rid2 = self.wait_ready(self.upload(data, "again.pdf").json()["id"])["id"]
        view2 = {q["qid"]: q for q in self.client.get(f"/api/rfps/{rid2}/questions").json()["questions"]}
        self.assertEqual(view2[staff["qid"]]["prefill"]["value"], 30)
        self.assertEqual(view2[turnover["qid"]]["prefill"]["values"]["FY 2024-25"], 100e6)
        self.assertIsNone(view2[staff["qid"]]["answer"])   # a suggestion, not an answer until confirmed

        report = self.client.get(f"/api/rfps/{rid}/report")
        self.assertIn("CONFLICT", report.text)

        # reviewer decision: eligibility 4 states no clear minimum number of similar projects
        similar = next(q for t, q in qs.items() if t.startswith("How many similar projects"))
        self.assertTrue(similar["decidable"])
        self.assertFalse(staff["decidable"])          # the RFP states 16: nobody may change that
        url = f"/api/rfps/{rid}/decisions/{similar['qid']}"
        self.assertEqual(self.client.put(f"/api/rfps/{rid}/decisions/{staff['qid']}", json={"threshold": 3})
                         .status_code, 422)
        self.assertEqual(self.client.put(url, json={"threshold": "three"}).status_code, 422)
        ev = self.client.put(f"/api/rfps/{rid}/answers/{similar['qid']}", json={"option": "value", "value": 2}).json()
        self.assertEqual(ev["results"][similar["qid"]]["status"], "needs_review")   # unclear: no guess
        view = self.client.put(url, json={"threshold": 3}).json()
        q = next(x for x in view["questions"] if x["qid"] == similar["qid"])
        self.assertEqual(q["rule"]["threshold"], 3)
        self.assertEqual(q["decision"]["threshold"], 3)
        self.assertFalse(any("not clear" in f for f in q["flags"]))   # the warning is answered by the decision
        self.assertEqual(view["evaluation"]["results"][similar["qid"]]["status"], "not_met")   # 2 < 3
        self.assertIn("set by a reviewer", view["evaluation"]["results"][similar["qid"]]["note"])
        ev = self.client.put(f"/api/rfps/{rid}/answers/{similar['qid']}", json={"option": "value", "value": 4}).json()
        self.assertEqual(ev["results"][similar["qid"]]["status"], "met")              # answers use the decision
        view = self.client.put(url, json={"threshold": None}).json()                  # removing it: back to review
        self.assertEqual(view["evaluation"]["results"][similar["qid"]]["status"], "needs_review")
        logged = [h["answer"] for h in self.client.get(f"/api/rfps/{rid}/answers/{similar['qid']}/history").json()]
        self.assertEqual([x["reviewer_decision"] for x in logged if "reviewer_decision" in x],
                         [{"threshold": 3, "note": ""}, None])
        self.client.post(f"/api/rfps/{rid}/profile")
        self.assertFalse(any("decision" in k for k in self.client.get("/api/profile").json()))


if __name__ == "__main__":
    unittest.main()
