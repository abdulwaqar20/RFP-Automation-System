"""End-to-end check on the scanned Sindh tender (SPHF, 80 pages, no text layer), against the human summary
"SPHF Summary - Current (Detailed brief).pdf".

OCR of this file takes ~13 minutes the first time, so the test runs only when its OCR cache exists (any earlier run
of the pipeline on the file creates it) or RFP_SLOW_TESTS=1. Set RFP_SPHF_PDF to point at the file.
"""
import os
import unittest
from pathlib import Path

PDF = Path(os.environ.get("RFP_SPHF_PDF", r"D:\Workspace\SPHF-AI-BiddingDoc(mubeen).pdf"))


def _cached() -> bool:
    if not PDF.is_file():
        return False
    from rfp_pipeline.ocr import cache_dir
    from rfp_pipeline.pdf_reader import file_hash
    root = cache_dir() / "ocr" / file_hash(PDF)[:16]
    return len(list(root.glob("*-page-150dpi.json"))) >= 80


@unittest.skipUnless(PDF.is_file() and (_cached() or os.environ.get("RFP_SLOW_TESTS")),
                     "SPHF PDF or its OCR cache not available (set RFP_SLOW_TESTS=1 to OCR it)")
class SphfRfpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from rfp_pipeline.pipeline import run
        from rfp_pipeline.questions import build_questions
        cls.r = run(PDF, progress=lambda *a: None)
        cls.facts = {f["data"]["key"]: f for f in cls.r["findings"] if "key" in f["data"]}
        cls.questions = build_questions(cls.r)

    def test_read_by_ocr_with_sindh_bds_layout(self):
        self.assertEqual(self.r["document"]["page_kinds"]["scanned"], 80)
        self.assertGreater(self.r["document"]["ocr"]["mean_confidence"], 0.95)
        self.assertEqual(self.r["profile"], "BDS_TABLE")
        # the document restarts its page numbering per part: PDF pages are cited instead
        self.assertIsNone(self.r["processing"]["printed_page_offset"])

    def test_values_match_the_summary(self):
        f = self.facts
        self.assertEqual(f["bid_security_amount"]["data"]["value"], 400000)
        self.assertEqual(f["bid_validity_days"]["data"]["value"], 45)   # not the ITB's "30 days after expiry"
        self.assertFalse(f["bid_validity_days"]["flags"])
        self.assertEqual(f["submission_deadline"]["data"]["value"], "2026-10-16T15:00")
        self.assertEqual(f["bid_opening"]["data"]["value"], "2026-10-16T15:00")
        self.assertEqual(f["bid_security_amount"]["sources"][0]["pdf_page"], 44)
        self.assertEqual(f["contract_id"]["data"]["value"], "PK-SPHF-21-NC-NCB")
        self.assertIn("Integrated Program Intelligence System", f["subject"]["data"]["value"])

    def test_ocr_warning_reaches_the_question(self):
        q = next(q for q in self.questions if "similar" in q["text"])
        self.assertTrue(any("low OCR confidence" in fl for fl in q["flags"]))

    def test_four_qualification_requirements(self):
        elig = sorted((x for x in self.r["findings"] if "label" in x["data"]), key=lambda x: x["data"]["label"])
        self.assertEqual([x["data"]["label"] for x in elig], ["a", "b", "c", "d"])
        self.assertIn("FBR/SRB", elig[0]["data"]["requirement"])
        self.assertIn("two (02) years of experience", elig[1]["data"]["requirement"])
        self.assertIn("one (01) similar nature contract", elig[2]["data"]["requirement"])
        self.assertEqual([a["value"] for a in elig[3]["data"]["amounts"]], [10e6])

    def test_lowest_evaluated_bid(self):
        method = next(x for x in self.r["findings"] if x["category"] == "EVAL_METHOD")
        self.assertEqual(method["data"]["method"], "lowest evaluated bid")
        self.assertIn("net price", method["data"]["text"])

    def test_questions(self):
        by_type = {q["type"] for q in self.questions}
        self.assertEqual(len(self.questions), 8)
        # the affidavit form (p.80) has no eligibility item, so it gets its own question; both forms are documents
        affidavit = next(q for q in self.questions if q["group"] == "bid_rules" and "Affidavit" in q["text"])
        self.assertIn("not blacklisted", affidavit["text"])
        self.assertEqual(affidavit["source"]["pdf_page"], 80)
        docs = sorted(q["text"] for q in self.questions if q["group"] == "documents")
        self.assertEqual(docs, ["Affidavit (non-blacklisting) on PKR 200 stamp paper", "Integrity Pact"])
        turnover = next(q for q in self.questions if q["type"] == "number_series")
        self.assertEqual(turnover["fields"], ["FY 2024-25", "FY 2025-26"])   # deadline Oct 2026, last two FYs
        self.assertEqual(turnover["rule"], {"kind": "avg_min", "threshold": 10e6, "unit": "PKR"})
        self.assertIn("count", by_type)
        self.assertTrue(any("400,000" in q["text"] for q in self.questions))


if __name__ == "__main__":
    unittest.main()
