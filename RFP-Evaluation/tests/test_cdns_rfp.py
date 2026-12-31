"""End-to-end check on the real CDNS RFP (P81748), against what a person read from it (plan.md §18.4 and the
2-page "CDNS RFP Understanding Document").

Set RFP_CDNS_PDF to the PDF's path, or keep it at the default location. Skipped when the file is missing.
"""
import os
import unittest
from pathlib import Path

from rfp_pipeline.pipeline import run

DEFAULT = Path.home() / "Downloads" / ("CDNS RFP - Provision & Implementation of Back Office Operations & "
                                       "Workflow Automation System.pdf")
PDF = Path(os.environ.get("RFP_CDNS_PDF", DEFAULT))


@unittest.skipUnless(PDF.is_file(), f"CDNS RFP not found at {PDF}")
class CdnsRfpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = run(PDF)
        cls.findings = cls.r["findings"]
        cls.facts = {f["data"]["key"]: f for f in cls.findings if "key" in f["data"]}

    def eligibility(self):
        return {f["data"]["number"]: f for f in self.findings
                if (f["category"].startswith("ELIG_") or f["category"] == "SECURITY") and "number" in f["data"]}

    def evaluation(self):
        return {f["data"]["number"]: f for f in self.findings if f["category"] == "EVAL_TECH"}

    def test_document(self):
        self.assertEqual(self.r["profile"], "EPADS_SBD")
        self.assertEqual(self.r["document"]["page_count"], 104)
        self.assertEqual(self.r["document"]["page_kinds"], {"digital": 104, "mixed": 0, "scanned": 0})
        self.assertEqual(self.r["processing"]["printed_page_offset"], 3)
        self.assertEqual(self.r["processing"]["warnings"], [])

    def test_key_sections_found_on_the_right_printed_pages(self):
        printed = {s["title"]: s["printed"] for s in self.r["sections"]}
        self.assertEqual(printed["Bids Data Sheet (BDS)"], 25)
        self.assertEqual(printed["Eligibility Criteria"], 30)
        self.assertEqual(printed["Evaluation Criteria"], 32)
        self.assertEqual(printed["Required Services"], 37)
        boiler = {s["title"] for s in self.r["sections"] if s["boilerplate"]}
        self.assertIn("Instructions to Bidders", boiler)
        self.assertNotIn("Eligibility Criteria", boiler)

    def test_seven_eligibility_criteria_all_need_proof(self):
        elig = self.eligibility()
        self.assertEqual(sorted(elig), [1, 2, 3, 4, 5, 6, 7])
        self.assertTrue(all(f["data"]["document_required"] for f in elig.values()))
        self.assertEqual(elig[3]["category"], "ELIG_FIN")
        self.assertEqual(elig[5]["category"], "ELIG_STAFF")
        self.assertEqual([a["value"] for a in elig[3]["data"]["amounts"]], [150e6])
        self.assertIn(16, [m["value"] for m in elig[5]["data"]["minimums"]])
        self.assertEqual(elig[3]["sources"][0]["printed_page"], 31)

    def test_glued_words_repaired_in_summary_but_not_in_quote(self):
        e4 = self.eligibility()[4]
        self.assertIn("indicating that", e4["data"]["requirement"])
        self.assertIn("three (3) years", e4["data"]["requirement"])
        self.assertIn("indicatingthat", e4["sources"][0]["text"])

    def test_knock_out_criteria_linked_to_scored_ones(self):
        links = {n: f["data"].get("also_scored_in") for n, f in self.eligibility().items()}
        self.assertEqual(links, {1: 1, 2: None, 3: 3, 4: 2, 5: 4, 6: None, 7: None})

    def test_evaluation_marks(self):
        method = next(f for f in self.findings if f["category"] == "EVAL_METHOD" and "technical_marks" in f["data"])
        d = method["data"]
        self.assertEqual((d["technical_weight_pct"], d["financial_weight_pct"]), (60, 40))
        self.assertEqual((d["technical_marks"], d["passing_marks"]), (60, 36))
        self.assertTrue(all(d["checks"].values()), d["checks"])
        ev = self.evaluation()
        self.assertEqual([ev[n]["data"]["max_marks"] for n in sorted(ev)], [5, 5, 10, 15, 5, 5, 5, 5, 5])
        self.assertTrue(all(not f["flags"] for f in ev.values()))

    def test_scoring_slabs(self):
        ev = self.evaluation()
        staff = ev[4]["data"]["slabs"]
        self.assertEqual(len(staff), 9)
        self.assertEqual((staff[0]["points"], staff[0]["range"]), (15, {"min": 48, "max": None}))
        self.assertEqual((staff[-1]["points"], staff[-1]["range"]), (3, {"min": 16, "max": 19}))
        money = ev[3]["data"]["slabs"]
        self.assertEqual([s["points"] for s in money], [10, 8, 6, 4])
        self.assertEqual(money[-1]["range"], {"min": 150e6, "max": 199e6, "unit": "PKR"})
        self.assertEqual([ev[n]["data"]["scored_by"] for n in (6, 7, 8, 9)], ["committee judgement"] * 4)

    def test_bid_rules_and_dates(self):
        f = self.facts
        self.assertIs(f["jv_allowed"]["data"]["value"], False)
        self.assertIs(f["alternative_bids"]["data"]["value"], False)
        self.assertEqual(f["bid_currency"]["data"]["value"], "PKR")
        self.assertEqual(f["bid_validity_days"]["data"]["value"], 180)
        self.assertEqual(f["bid_validity_days"]["data"]["confirmed_by_sources"], 2)
        self.assertEqual(f["performance_guarantee_pct"]["data"]["value"], 5.0)
        self.assertEqual(f["submission_deadline"]["data"]["value"], "2026-10-06T11:00")
        self.assertEqual(f["bid_opening"]["data"]["value"], "2026-10-06T11:30")
        self.assertEqual(f["clarification_deadline"]["data"]["value"], "2026-09-28")
        self.assertEqual(f["contract_id"]["data"]["value"], "P81748")

    def test_annex_terms_from_the_summary(self):
        f = self.facts
        self.assertEqual(f["uptime_pct"]["data"]["value"], 99.5)
        self.assertEqual(f["delay_penalty"]["data"]["value"], "0.1/day cap 10")
        self.assertEqual(f["completion_max_months"]["data"]["value"], 9)
        self.assertEqual(f["as_is_report_weeks"]["data"]["value"], 4)
        self.assertEqual(f["contract_signing_days"]["data"]["value"], 10)
        self.assertEqual(f["onsite_support_years"]["data"]["value"], 3)

    def test_bid_security_conflict_is_flagged_not_resolved(self):
        f = self.facts["bid_security_amount"]
        self.assertIn("conflict: needs a human decision", f["flags"])
        values = {str(v["value"]): v["pages"] for v in f["data"]["values"]}
        self.assertEqual(values, {"1800000.0": [37], "not applicable": [1], "1% of bid value": [92]})

    def test_documents_checklist(self):
        docs = [f for f in self.findings if f["category"] == "DOC_REQ"]
        listed = [d for d in docs if "form" not in d["data"]]
        self.assertEqual(len(listed), 17)          # BDS 6 "documents required along with the bid"
        self.assertIn("Ready POC/MVP", [d["summary"] for d in listed])
        # plus the Integrity Pact form (p.67, contracts worth Rs.10 million or more), not in the BDS list
        forms = [d for d in docs if "form" in d["data"]]
        self.assertEqual([(d["summary"], d["sources"][0]["printed_page"]) for d in forms], [("Integrity Pact", 67)])

    def test_every_finding_cites_a_page(self):
        for f in self.findings:
            self.assertTrue(f["sources"], f["id"])
            for s in f["sources"]:
                self.assertTrue(s["pdf_page"] >= 1 and s["text"], f["id"])


if __name__ == "__main__":
    unittest.main()
