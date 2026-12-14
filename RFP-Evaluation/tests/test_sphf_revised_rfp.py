"""The revised SPHF tender (98 pages, mixed scanned and digital): its terms of reference state the eligibility
criteria in a "# | Criterion | Requirement | Evidence" table (p.75-76) that "replace the qualification requirements in
BDS ITB 13.3(d)". The app must ask about the table's criteria, not the replaced data-sheet items, and turn the Evidence
column into the document checklist.

Runs when the file and its OCR cache exist (or RFP_SLOW_TESTS=1). Set RFP_SPHF_REVISED_PDF to point at the file.
"""
import os
import unittest
from pathlib import Path

PDF = Path(os.environ.get("RFP_SPHF_REVISED_PDF",
                          Path.home() / "Downloads" / "Revised Bidding Documents FINAL rfp.pdf"))


def _cached() -> bool:
    if not PDF.is_file():
        return False
    from rfp_pipeline.ocr import cache_dir
    from rfp_pipeline.pdf_reader import file_hash
    return any((cache_dir() / "ocr" / file_hash(PDF)[:16]).glob("*-page-150dpi.json"))


@unittest.skipUnless(PDF.is_file() and (_cached() or os.environ.get("RFP_SLOW_TESTS")),
                     "revised SPHF PDF or its OCR cache not available (set RFP_SLOW_TESTS=1 to OCR it)")
class SphfRevisedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from rfp_pipeline.pipeline import run
        from rfp_pipeline.questions import build_questions
        cls.r = run(PDF, progress=lambda *a: None)
        cls.questions = build_questions(cls.r)
        cls.elig = sorted((f for f in cls.r["findings"] if "requirement" in f["data"]),
                          key=lambda f: f["data"]["number"])

    def test_table_criteria_replace_the_data_sheet(self):
        self.assertEqual([f["data"]["criterion"] for f in self.elig],
                         ["Registration", "Relevant experience", "Digitization system experience",
                          "Financial capacity", "Integrity", "Data sovereignty"])
        self.assertEqual([f["sources"][0]["pdf_page"] for f in self.elig], [75] * 5 + [76])
        replaced = [f for f in self.r["findings"] if f["data"].get("replaced_by_page")]
        self.assertEqual(len(replaced), 4)
        self.assertTrue(any("replace" in w for w in self.r["processing"]["warnings"]))

    def test_questions_follow_the_table(self):
        q = {x["qid"]: x for x in self.questions}
        self.assertEqual(q["Q-02"]["rule"], {"kind": "min", "threshold": 4})               # 4 years, not 2
        self.assertIn("in the last 3 years", q["Q-03"]["text"])                           # BDS said 2 years
        self.assertIn("100,000 pages", q["Q-03"]["source"]["text"])
        self.assertEqual(q["Q-04"]["rule"], {"kind": "avg_min", "threshold": 10e6, "unit": "PKR"})
        self.assertIn("not blacklisted", q["Q-05"]["text"])
        self.assertIn("Data Sovereignty and AI Governance Undertaking", q["Q-06"]["text"])
        self.assertIn("Proof: Audited financial statements or bank statements.", q["Q-04"]["help"])

    def test_evidence_column_becomes_the_checklist(self):
        docs = [x["text"] for x in self.questions if x["group"] == "documents"]
        self.assertIn("Affidavit on stamp paper", docs)
        self.assertIn("Annex D", docs)
        self.assertIn("Integrity Pact", docs)       # from the forms; the affidavit form is already covered
        self.assertEqual(len(docs), 7)


if __name__ == "__main__":
    unittest.main()
