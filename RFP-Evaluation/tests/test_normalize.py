import unittest

from rfp_pipeline.normalize import (format_pkr, parse_datetimes, parse_durations, parse_minimums, parse_money,
                                    parse_range, readable_text, repair_spaces, search_text)


class MoneyTest(unittest.TestCase):
    def values(self, text):
        return [m["value"] for m in parse_money(text)]

    def test_pakistani_formats(self):
        self.assertEqual(self.values("turnover of PKR 150 million over"), [150e6])
        self.assertEqual(self.values("Bid Security : 1800000 PKR"), [1.8e6])
        self.assertEqual(self.values("Rs. 1,800,000/- only"), [1.8e6])
        self.assertEqual(self.values("Rs.100 stamp paper"), [100])
        self.assertEqual(self.values("Rs. 18 Lac"), [1.8e6])
        self.assertEqual(self.values("PKR 1.5 Crore"), [15e6])
        self.assertEqual(self.values("Rs 2 billion"), [2e9])

    def test_two_amounts_in_order(self):
        self.assertEqual(self.values("between PKR 250 million and PKR 299 million"), [250e6, 299e6])

    def test_plain_numbers_are_not_money(self):
        self.assertEqual(self.values("at least 16 staff for 3 years"), [])

    def test_format(self):
        self.assertEqual(format_pkr(1.8e6), "PKR 1.8 million")
        self.assertEqual(format_pkr(150e6), "PKR 150 million")
        self.assertEqual(format_pkr(100), "PKR 100")


class DurationTest(unittest.TestCase):
    def test_digits_in_brackets_win(self):
        self.assertEqual([(d["value"], d["unit"]) for d in parse_durations("one hundred and eighty (180) days")],
                         [(180, "day")])
        self.assertEqual([(d["value"], d["unit"]) for d in parse_durations("twenty-eight (28) days")], [(28, "day")])

    def test_glued_and_plain(self):
        self.assertEqual([(d["value"], d["unit"]) for d in parse_durations("for at least three (3)years")],
                         [(3, "year")])
        self.assertEqual([(d["value"], d["unit"]) for d in parse_durations("within 9 months")], [(9, "month")])
        self.assertEqual([(d["value"], d["unit"]) for d in parse_durations("for three years")], [(3, "year")])

    def test_minimums(self):
        self.assertEqual([m["value"] for m in parse_minimums("a minimum of 16 full-time staff")], [16])
        self.assertEqual([m["value"] for m in parse_minimums("at least two (2) years")], [2])


class DateTest(unittest.TestCase):
    def test_epads_dates(self):
        self.assertEqual(parse_datetimes("Tuesday, October 6, 2026 11:00 AM")[0]["iso"], "2026-10-06T11:00")
        self.assertEqual(parse_datetimes("Monday, September 28, 2026")[0]["iso"], "2026-09-28")

    def test_day_first_dates_with_ordinals(self):
        self.assertEqual(parse_datetimes("Date: 24th September 2026")[0]["iso"], "2026-09-24")
        self.assertEqual(parse_datetimes("on 16th October 2026 at 03:00 PM")[0]["iso"], "2026-10-16T15:00")
        self.assertEqual(parse_datetimes("1st December, 2026")[0]["iso"], "2026-12-01")

    def test_time_before_date(self):
        self.assertEqual(parse_datetimes("opening: 03:00 pm on 16th October 2026, at Bungalow # 20")[0]["iso"],
                         "2026-10-16T15:00")

    def test_impossible_date_is_dropped(self):
        self.assertEqual(parse_datetimes("31st September 2026"), [])

    def test_noon_and_midnight(self):
        self.assertEqual(parse_datetimes("October 6, 2026 12:30 PM")[0]["iso"], "2026-10-06T12:30")
        self.assertEqual(parse_datetimes("October 6, 2026 12:15 AM")[0]["iso"], "2026-10-06T00:15")


class RangeTest(unittest.TestCase):
    def test_slab_conditions(self):
        self.assertEqual(parse_range("Staff strength 44-47"), {"min": 44, "max": 47})
        self.assertEqual(parse_range("Staff strength of 48 or above"), {"min": 48, "max": None})
        self.assertEqual(parse_range("AI related turnover between PKR 250 million and PKR 299 million"),
                         {"min": 250e6, "max": 299e6, "unit": "PKR"})
        self.assertEqual(parse_range("AI related turnover of PKR 300 million or above"),
                         {"min": 300e6, "max": None, "unit": "PKR"})
        self.assertEqual(parse_range("Five or more client references"), {"min": 5, "max": None})
        self.assertEqual(parse_range("Four AI powered systems"), {"min": 4, "max": 4})

    def test_unknown_condition(self):
        self.assertIsNone(parse_range("Excellent methodology"))


class TextTest(unittest.TestCase):
    def test_glued_words_repaired_for_display(self):
        self.assertEqual(readable_text("certificate indicatingthat systems"), "certificate indicating that systems")
        self.assertEqual(readable_text("in AIrelated project"), "in AI related project")
        self.assertEqual(readable_text("contracts thatsuffice the"), "contracts that suffice the")
        self.assertEqual(readable_text("can bedeclaration by"), "can be declaration by")
        self.assertEqual(readable_text("at least three (3)years."), "at least three (3) years.")

    def test_ocr_spaces_restored(self):
        self.assertEqual(repair_spaces("Governmentof Sindh towardsthe cost ofSindhFlood EmergencyHousingReconstruction"),
                         "Government of Sindh towards the cost of Sindh Flood Emergency Housing Reconstruction")
        self.assertEqual(repair_spaces("DEVELOPMENTANDDEPLOYMENTOFAN"), "DEVELOPMENT AND DEPLOYMENT OF AN")
        self.assertEqual(repair_spaces("SindhPeople's Housingfor"), "Sindh People's Housing for")

    def test_ocr_digit_and_fullwidth_fixes(self):
        self.assertEqual(repair_spaces("at least two (O2) years"), "at least two (02) years")
        self.assertEqual(repair_spaces("one (O1) contract"), "one (01) contract")
        self.assertEqual(repair_spaces("b？The firm （SPHF）"), "b?The firm (SPHF)")
        self.assertEqual(repair_spaces("Our Office"), "Our Office")   # words with O are not numbers

    def test_unknown_words_and_codes_left_alone(self):
        for text in ["Affectees", "SFEHRP", "PK-SPHF-21-NC-NCB", "PKR 400,000", "procurement.officer@sphf.gos.pk",
                     "EPADS", "QCBS"]:
            self.assertEqual(repair_spaces(text), text)

    def test_search_text(self):
        self.assertEqual(search_text("Three‑Years on‑site\xa0support"), "three-years on-site support")
        self.assertIn("at least", search_text("running for atleast 6 months"))


if __name__ == "__main__":
    unittest.main()
