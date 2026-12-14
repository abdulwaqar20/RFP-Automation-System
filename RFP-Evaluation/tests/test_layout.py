"""Line joining and header/footer removal, on synthetic pages (no PDF needed)."""
import unittest

from rfp_pipeline.cleaning import strip_headers_footers
from rfp_pipeline.models import Line, Page
from rfp_pipeline.pdf_reader import _rows_to_lines


def piece(text, x0, x1, y=100.0, size=11.0, page=1):
    return Line(page=page, x0=x0, y0=y, x1=x1, y1=y + size, text=text, size=size, bold=False)


class RowJoinTest(unittest.TestCase):
    def test_justified_words_are_joined(self):
        lines = _rows_to_lines([piece("Single", 100, 140), piece("Stage-Two", 150, 210), piece("Envelope", 222, 280)])
        self.assertEqual([l.text for l in lines], ["Single Stage-Two Envelope"])

    def test_marks_column_stays_separate(self):
        # measured on the CDNS RFP: criterion text ends 26-30 pt before its marks
        lines = _rows_to_lines([piece("2. Bidders must provide evidence of similar", 65, 733), piece("5", 760, 767)])
        self.assertEqual([l.text for l in lines], ["2. Bidders must provide evidence of similar", "5"])

    def test_yes_column_stays_separate(self):
        lines = _rows_to_lines([piece("7. Bid security in original.", 65, 206), piece("Yes", 729, 748)])
        self.assertEqual(len(lines), 2)

    def test_list_marker_is_joined_to_its_text(self):
        lines = _rows_to_lines([piece("iii)", 70, 85), piece("The proposed Agentic AI platform", 107, 400)])
        self.assertEqual([l.text for l in lines], ["iii) The proposed Agentic AI platform"])

    def test_rows_are_split_by_height(self):
        lines = _rows_to_lines([piece("first", 65, 100, y=100), piece("second", 65, 110, y=120)])
        self.assertEqual([l.text for l in lines], ["first", "second"])


class OcrRowTest(unittest.TestCase):
    def ocr_box(self, text, x0, x1, y0, y1, conf):
        return Line(page=1, x0=x0, y0=y0, x1=x1, y1=y1, text=text, size=y1 - y0, bold=False, source="ocr", conf=conf)

    def test_boxes_of_different_height_on_one_row_are_joined(self):
        # OCR boxes on the same row: tops differ by 4 pt, centres by ~1 pt
        lines = _rows_to_lines([self.ocr_box("1.", 96, 104, 250, 260, 0.99),
                                self.ocr_box("The Sindh People's Housing", 118, 300, 246, 262, 0.95)], ocr=True)
        self.assertEqual([l.text for l in lines], ["1. The Sindh People's Housing"])
        self.assertEqual(lines[0].source, "ocr")
        self.assertEqual(lines[0].conf, 0.95)  # the weakest part counts

    def test_next_ocr_row_stays_separate(self):
        lines = _rows_to_lines([self.ocr_box("first row", 96, 200, 250, 262, 0.9),
                                self.ocr_box("second row", 96, 200, 264, 276, 0.9)], ocr=True)
        self.assertEqual(len(lines), 2)


class MissingLineTest(unittest.TestCase):
    def box(self, y, text, x0=100):
        return {"x0": x0, "y0": y, "x1": 400, "y1": y + 12, "text": text, "conf": 0.95}

    def test_gap_before_lowercase_line_is_suspicious(self):
        from rfp_pipeline.ocr import missing_line_suspected
        rows = [self.box(100 + 25 * i, f"Line {i} of normal text.") for i in range(6)]
        normal = rows + [self.box(250, "The next sentence starts here.")]
        self.assertFalse(missing_line_suspected(normal))
        skipped = rows + [self.box(300, "providing these types of services.")]   # a line is missing at y=250
        self.assertTrue(missing_line_suspected(skipped))

    def test_second_reading_only_adds_what_is_missing(self):
        from rfp_pipeline.ocr import _union
        first = [self.box(100, "a) first"), self.box(150, "providing")]
        second = [self.box(100, "a) first"), self.box(125, "b) The firm must"), self.box(150, "providing")]
        self.assertEqual([b["text"] for b in _union(first, second)], ["a) first", "providing", "b) The firm must"])


class BdsTableTest(unittest.TestCase):
    def test_rows_and_qualification_items(self):
        from rfp_pipeline.profiles.bds_table import Extractor
        page = Page(number=1, width=612, height=792, kind="scanned")
        rows = [("ITB 13.3 (d)", 96, 96), ("Qualification requirements:", 207, 96),
                ("a) The firm must be registered with FBR.", 223, 110),
                ("b？The firm must have at least two (02) years of experience.", 224, 125),
                ("The firm must have completed at least one (01) similar contract.", 242, 140),
                ("ITB 15.1", 96, 159), ("Amount of bid security: PKR 400,000", 207, 157),
                ("ITB 16.1", 96, 175), ("Bid validity period: 45 days", 207, 174)]
        from rfp_pipeline.normalize import repair_spaces
        # label boxes end around x=160 (as measured on SPHF p.44); values start at x=207
        page.lines = [Line(page=1, x0=x, y0=y, x1=x + 60 if x < 200 else 560, y1=y + 12, text=repair_spaces(t),
                           size=12, bold=False, source="ocr", conf=0.97) for t, x, y in rows]
        ex = Extractor([page], [])
        ex.run()
        items = [f for f in ex.findings if "label" in f["data"]]
        self.assertEqual([f["data"]["label"] for f in items], ["a", "b", "c"])
        facts = {f["key"]: f["value"] for f in ex.facts}
        self.assertEqual(facts["bid_security_amount"], 400000)
        self.assertEqual(facts["bid_validity_days"], 45)


class HeaderFooterTest(unittest.TestCase):
    def make_pages(self, n=6):
        pages = []
        for i in range(1, n + 1):
            page = Page(number=i, width=595, height=842, kind="digital")
            page.lines = [
                piece(f"Body text of page {i}", 70, 400, y=300, page=i),
                piece("e-Pak Acquisition and Disposal System (EPADS) generated document | © 2026", 31, 278, y=821,
                      size=7, page=i),
                piece(f"Page {i + 10} of 101", 520, 560, y=821, size=7, page=i),
            ]
            pages.append(page)
        return pages

    def test_footer_removed_and_printed_page_read(self):
        pages = self.make_pages()
        summary = strip_headers_footers(pages)
        self.assertTrue(all(len(p.lines) == 1 for p in pages))
        self.assertEqual([p.printed for p in pages], [11, 12, 13, 14, 15, 16])
        self.assertEqual(summary["printed_page_offset"], -10)

    def test_restarting_numbering_falls_back_to_pdf_pages(self):
        pages = self.make_pages(10)
        for i, p in enumerate(pages[5:]):   # second part restarts at page 1
            p.lines[2].text = f"Page {i + 1} of 101"
        summary = strip_headers_footers(pages)
        self.assertTrue(all(p.printed is None for p in pages))
        self.assertIsNone(summary["printed_page_offset"])
        self.assertTrue(summary["printed_numbering"].startswith("inconsistent"))

    def test_body_text_in_band_but_not_repeating_is_kept(self):
        pages = self.make_pages()
        pages[0].lines.append(piece("A one-off note at the bottom", 70, 300, y=800, page=1))
        strip_headers_footers(pages)
        self.assertIn("A one-off note at the bottom", [l.text for l in pages[0].lines])


if __name__ == "__main__":
    unittest.main()
