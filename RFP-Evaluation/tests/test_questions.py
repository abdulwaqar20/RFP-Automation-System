"""Questions (Part B) and evaluation (Part C) on the real CDNS RFP, with realistic answer scenarios."""
import unittest
from datetime import date

from rfp_pipeline.evaluate import evaluate
from rfp_pipeline.questions import build_questions, last_financial_years

from .test_cdns_rfp import PDF


class FinancialYearTest(unittest.TestCase):
    def test_last_completed_pakistani_fys(self):
        self.assertEqual(last_financial_years(3, date(2026, 10, 6)), ["FY 2023-24", "FY 2024-25", "FY 2025-26"])
        self.assertEqual(last_financial_years(2, date(2026, 5, 1)), ["FY 2023-24", "FY 2024-25"])
        self.assertEqual(last_financial_years(1, date(2026, 7, 1)), ["FY 2025-26"])


class PlaceTest(unittest.TestCase):
    def test_place_kept_in_question(self):
        from rfp_pipeline.questions import _place
        self.assertEqual(_place("two (02) years of experience in providing these services in Sindh Province."),
                         " in Sindh Province")
        self.assertEqual(_place("experience in AI-related projects"), "")
        self.assertEqual(_place("experience in Sindhi language services"), "")


class GapsTest(unittest.TestCase):
    """Every answered mandatory question that keeps the verdict from 'eligible' is listed as a gap, with its reason."""
    def q(self, qid, qtype="yes_no"):
        return {"qid": qid, "type": qtype, "group": "eligibility", "mandatory": True, "rule": {"kind": "yes"},
                "options": ["yes", "no", "unsure", "na"], "text": qid, "source": {"page": 1}, "flags": []}

    def test_unsure_and_na_are_gaps_unanswered_is_not(self):
        qs = [self.q("Q-01"), self.q("Q-02"), self.q("Q-03"), self.q("Q-04")]
        ev = evaluate(qs, {"Q-01": {"option": "yes"}, "Q-02": {"option": "unsure"}, "Q-03": {"option": "na"}})
        self.assertEqual(ev["verdict"], "needs_review")
        self.assertEqual([g["qid"] for g in ev["gaps"]], ["Q-02", "Q-03"])


@unittest.skipUnless(PDF.is_file(), f"CDNS RFP not found at {PDF}")
class CdnsQuestionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from rfp_pipeline.pipeline import run
        cls.result = run(PDF)
        cls.questions = build_questions(cls.result)
        cls.q = {q["qid"]: q for q in cls.questions}
        m = next(f for f in cls.result["findings"] if f["category"] == "EVAL_METHOD" and "technical_marks" in f["data"])
        cls.method = m["data"]

    def by_criterion(self, n):
        return next(q for q in self.questions if q["scoring"] and q["scoring"]["criterion"] == n)

    def good_answers(self):
        a = {}
        for q in self.questions:
            if q["group"] == "documents":
                a[q["qid"]] = {"option": "have"}
            elif q["type"] == "yes_no":
                a[q["qid"]] = {"option": "yes"}
            elif q["type"] == "readiness":
                a[q["qid"]] = {"option": "ready"}
        a[self.by_criterion(1)["qid"]] = {"option": "value", "value": 7}          # years in IT
        a[self.by_criterion(3)["qid"]] = {"option": "value", "values": {
            "FY 2023-24": 100e6, "FY 2024-25": 100e6, "FY 2025-26": 110e6}}      # 310 M total
        a[self.by_criterion(2)["qid"]] = {"option": "value", "value": 4}          # similar systems
        a[self.by_criterion(4)["qid"]] = {"option": "value", "value": 30}         # staff
        a[self.by_criterion(5)["qid"]] = {"option": "value", "value": 5}          # client references
        return a

    def test_question_set(self):
        groups = [q["group"] for q in self.questions]
        self.assertEqual(groups.count("eligibility"), 6)      # eligibility #7 (bid security) is under bid rules
        self.assertEqual(groups.count("bid_rules"), 3)
        self.assertEqual(groups.count("scoring"), 5)
        self.assertEqual(groups.count("documents"), 18)   # 17 from BDS 6 + the Integrity Pact form
        turnover = self.by_criterion(3)
        self.assertEqual(turnover["type"], "number_series")
        self.assertEqual(turnover["fields"], ["FY 2023-24", "FY 2024-25", "FY 2025-26"])
        self.assertEqual(turnover["rule"], {"kind": "sum_min", "threshold": 150e6, "unit": "PKR"})
        self.assertEqual(self.by_criterion(4)["rule"], {"kind": "min", "threshold": 16})
        self.assertEqual(self.by_criterion(1)["scoring"]["offset"], 3)

    def test_unclear_threshold_is_flagged_not_guessed(self):
        projects = self.by_criterion(2)
        self.assertIsNone(projects["rule"])
        self.assertTrue(any("not clear" in f for f in projects["flags"]))

    def test_conflict_reaches_the_bid_security_question(self):
        q = next(q for q in self.questions if "bid security" in q["text"])
        self.assertIn("contradictory", q["text"])
        self.assertIn("conflict: needs a human decision", q["flags"])

    def test_every_question_quotes_the_rfp(self):
        for q in self.questions:
            self.assertTrue(q["source"]["text"] and q["source"]["pdf_page"], q["qid"])

    def test_strong_company(self):
        ev = evaluate(self.questions, self.good_answers(), self.method)
        # everything met except the projects question, whose RFP threshold is unclear
        self.assertEqual(ev["verdict"], "needs_review")
        self.assertEqual([g["qid"] for g in ev["gaps"]], [self.by_criterion(2)["qid"]])
        pts = {q["scoring"]["criterion"]: ev["results"][q["qid"]]["points"] for q in self.questions if q["scoring"]}
        self.assertEqual(pts[1], {"min": 4, "max": 4})     # 7 years = 4 beyond the base 3
        self.assertEqual(pts[3], {"min": 10, "max": 10})   # PKR 310 M >= 300 M
        self.assertEqual(pts[2], {"min": 4, "max": 4})
        self.assertEqual(pts[4], {"min": 7, "max": 7})     # 30 staff: slab 28-31
        self.assertEqual(pts[5], {"min": 5, "max": 5})
        self.assertEqual(ev["score"], {"min": 42.0, "max": 50.0, "total": 60, "passing": 36, "outlook": "likely_pass"})
        self.assertEqual(ev["documents_to_prepare"], [])

    def test_too_few_staff_is_not_eligible(self):
        answers = self.good_answers()
        answers[self.by_criterion(4)["qid"]] = {"option": "value", "value": 12}
        ev = evaluate(self.questions, answers, self.method)
        self.assertEqual(ev["verdict"], "not_eligible")
        self.assertIn(self.by_criterion(4)["qid"], [g["qid"] for g in ev["gaps"] if g["status"] == "not_met"])

    def test_turnover_just_below_threshold_fails(self):
        answers = self.good_answers()
        answers[self.by_criterion(3)["qid"]] = {"option": "value", "values": {
            "FY 2023-24": 50e6, "FY 2024-25": 50e6, "FY 2025-26": 49.9e6}}
        r = evaluate(self.questions, answers, self.method)["results"][self.by_criterion(3)["qid"]]
        self.assertEqual(r["status"], "not_met")
        self.assertEqual(r["points"], {"min": 0, "max": 0})

    def test_slab_boundaries(self):
        staff = self.by_criterion(4)["qid"]
        for value, points in [(16, 3), (19, 3), (20, 4), (47, 13), (48, 15), (100, 15)]:
            answers = {staff: {"option": "value", "value": value}}
            self.assertEqual(evaluate(self.questions, answers, self.method)["results"][staff]["points"]["min"],
                             points, value)

    def test_nothing_answered(self):
        ev = evaluate(self.questions, {}, self.method)
        self.assertEqual(ev["verdict"], "needs_review")
        self.assertEqual(ev["score"]["min"], 0)
        self.assertEqual(ev["score"]["max"], 60)
        self.assertEqual(ev["score"]["outlook"], "uncertain")
        self.assertEqual(len(ev["documents_to_prepare"]), 18)


if __name__ == "__main__":
    unittest.main()
