"""Technical marks of the HEMIS (two lots, "Weightage" table) and PSEB (unnumbered EPADS criteria) tenders.
Set RFP_HEMIS_PDF / RFP_PSEB_PDF to run."""
import os
import unittest
from pathlib import Path

from rfp_pipeline.evaluate import evaluate
from rfp_pipeline.pipeline import run
from rfp_pipeline.questions import build_questions

HEMIS = Path(os.environ.get("RFP_HEMIS_PDF", "hemis.pdf"))
PSEB = Path(os.environ.get("RFP_PSEB_PDF", "pseb.pdf"))


def marks(pdf):
    result = run(pdf, ocr=False)
    return result, [f["data"] for f in result["findings"] if f["category"] == "EVAL_TECH"]


@unittest.skipUnless(HEMIS.is_file(), "HEMIS PDF not found")
class HemisTest(unittest.TestCase):
    def test_marks_per_lot(self):
        result, found = marks(HEMIS)
        for lot in ("Lot-I", "Lot-II"):
            self.assertEqual([6, 10, 70, 8, 1, 1, 4], [d["max_marks"] for d in found if d["lot"] == lot])
        method = next(f["data"] for f in result["findings"] if "technical_marks" in f["data"])
        score = evaluate(build_questions(result), {}, method)["score"]
        self.assertEqual((100, 100, 70), (score["max"], score["total"], score["passing"]))
        self.assertEqual(["Lot-I", "Lot-II"], [s["lot"] for s in score["lots"]])

    def test_eligibility_per_lot(self):
        result = run(HEMIS, ocr=False)
        questions = build_questions(result)
        elig = [q for q in questions if q["group"] == "eligibility"]
        self.assertEqual(14, len(elig))
        security = next(q for q in questions if "bid security" in q["text"])
        self.assertIn("650,000", security["text"])
        self.assertIn("600,000", security["text"])
        self.assertEqual("needs_review", evaluate(questions, {})["verdict"])
        # passing every requirement of one lot (and the bid rules) is enough
        yes = {q["qid"]: {"option": "yes"} for q in questions
               if q["mandatory"] and q.get("lot") in (None, "Lot-I")}
        ev = evaluate(questions, yes)
        self.assertEqual("eligible", ev["verdict"])
        self.assertEqual("needs_review", ev["lot_verdicts"]["Lot-II"])


@unittest.skipUnless(PSEB.is_file(), "PSEB PDF not found")
class PsebTest(unittest.TestCase):
    def test_marks(self):
        result, found = marks(PSEB)
        self.assertEqual([10, 15, 10, 10, 20, 10, 25], [d["max_marks"] for d in found])
        self.assertEqual(14, sum("requirement" in f["data"] for f in result["findings"]))
