"""Eligibility criteria laid out as a numbered table: "# | Criterion | Requirement | Evidence".

Terms of reference and addenda often state the real eligibility criteria in such a table, sometimes replacing the
qualification requirements of the Bid Data Sheet (revised SPHF tender p.75: "These criteria replace the qualification
requirements in BDS ITB 13.3(d)"). Columns are taken from the header row. On digital pages every word is placed in its
column by position (a row's cells are often printed so close together that they read as one line); on OCR'd pages
every OCR box is. A row starts at a number in the first column and may continue on the next page, where the header is
usually repeated. The Evidence column says which documents prove each criterion.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

from .models import Line, Page, SourceRef
from .normalize import clean_text, parse_durations, parse_minimums, parse_money, readable_text, search_text
from .rules import categorize

HEADING = re.compile(r"\b(?:eligibility|qualification)\s+(?:criteria|requirements)\b", re.I)
REPLACES = re.compile(r"\b(?:replaces?|supersedes?|instead of|in place of)\b", re.I)
COLUMNS = {
    "number": re.compile(r"^(?:#|s\.?\s*no\.?|sr\.?(?:\s*no\.?)?|no\.?)$", re.I),
    "criterion": re.compile(r"^(?:criteri(?:on|a)|item|parameter|area)$", re.I),
    "requirement": re.compile(r"^(?:minimum\s+)?requirements?$|^description$", re.I),
    "evidence": re.compile(r"^(?:evidence|proof|means of verification|(?:supporting\s+)?documents?(?:\s+required)?)$",
                           re.I),
}
ROW_NUMBER = re.compile(r"^\d{1,2}[.)]?$")
SAME_ROW = 3.0
ELIGIBILITY_CATEGORIES = ("ELIG_FIN", "ELIG_STAFF", "ELIG_TECH", "ELIG_CERT", "ELIG_STRUCT", "ELIG_LEGAL")


@dataclass
class Word:
    page: int
    x0: float
    y0: float
    text: str
    conf: float | None = None


@dataclass
class Row:
    number: int
    page: int
    cells: dict[str, list[Word]] = field(default_factory=dict)

    def text(self, column: str) -> str:
        words = sorted(self.cells.get(column, []), key=lambda w: (w.page, w.y0, w.x0))
        lines: list[list[Word]] = []
        for w in words:   # words of one printed line can differ slightly in height
            if lines and lines[-1][0].page == w.page and abs(lines[-1][0].y0 - w.y0) <= SAME_ROW:
                lines[-1].append(w)
            else:
                lines.append([w])
        return readable_text(" ".join(" ".join(x.text for x in sorted(l, key=lambda x: x.x0)) for l in lines))

    def conf(self) -> float | None:
        values = [w.conf for ws in self.cells.values() for w in ws if w.conf is not None]
        return min(values) if values else None


def _header(page: Page) -> dict[str, float] | None:
    """Column start positions when the page has a header row with at least a number and a requirement column."""
    by_row: list[list[Line]] = []
    for line in sorted(page.lines, key=lambda l: (l.y0, l.x0)):
        if by_row and abs(by_row[-1][0].y0 - line.y0) <= SAME_ROW:
            by_row[-1].append(line)
        else:
            by_row.append([line])
    for row in by_row:
        cols = {}
        for line in row:
            for name, pattern in COLUMNS.items():
                if name not in cols and pattern.match(line.text.strip()):
                    cols[name] = line.x0
        if "number" in cols and "requirement" in cols:
            cols["_y"] = row[0].y1
            return cols
    return None


def _words(doc: pymupdf.Document | None, page: Page) -> list[Word]:
    """Words on the page that are part of its cleaned text (headers, footers and page numbers excluded)."""
    kept = [l for l in page.lines]
    if page.kind == "digital" and doc is not None:
        out = []
        for x0, y0, x1, y1, text, *_ in doc[page.number - 1].get_text("words"):
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if any(l.x0 - 1 <= cx <= l.x1 + 1 and l.y0 - 1 <= cy <= l.y1 + 1 for l in kept):
                out.append(Word(page.number, x0, y0, clean_text(text)))
        return out
    return [Word(page.number, l.x0, l.y0, l.text, l.conf) for l in kept]


def _column(cols: dict[str, float], x: float) -> str:
    order = sorted((v, k) for k, v in cols.items() if not k.startswith("_"))
    name = order[0][1]
    for start, k in order:
        if x >= start - 2:
            name = k
    return name


def read(pdf: str | Path | None, pages: list[Page]) -> dict | None:
    """The first numbered eligibility criteria table after an eligibility heading, or None."""
    doc = pymupdf.open(pdf) if pdf and Path(pdf).is_file() else None
    try:
        for i, page in enumerate(pages):
            heading = next((l for l in page.lines if HEADING.search(l.text) and len(l.text) < 90), None)
            if heading is None:
                continue
            cols = _header(page)
            if cols is None or cols["_y"] < heading.y0:
                continue
            intro = " ".join(l.text for l in page.lines if heading.y0 <= l.y0 < cols["_y"])
            rows = _rows(doc, pages, i, cols)
            if len(rows) >= 2 and all(r.text("requirement") for r in rows):
                return {"heading": heading, "intro": intro, "replaces": bool(REPLACES.search(intro)), "rows": rows}
    finally:
        if doc is not None:
            doc.close()
    return None


def _rows(doc, pages: list[Page], start: int, cols: dict[str, float]) -> list[Row]:
    rows: list[Row] = []
    left = cols["number"] - 3          # anything starting left of the table ends it
    top = cols["_y"]
    for page in pages[start:start + 3]:   # a table rarely spans more than three pages
        if page is not pages[start]:
            again = _header(page)
            top = again["_y"] if again else 0
            if again:
                cols = {k: v for k, v in again.items()}
        words = sorted((w for w in _words(doc, page) if w.y0 > top + 1), key=lambda w: (w.y0, w.x0))
        ended = False
        for w in words:
            if w.x0 < left:
                ended = True
                break
            col = _column(cols, w.x0)
            if col == "number":
                if ROW_NUMBER.match(w.text):
                    rows.append(Row(int(w.text.strip(".)")), page.number))
                continue
            if rows:
                rows[-1].cells.setdefault(col, []).append(w)
        if ended:
            break
    return rows


def findings(table: dict, pages: list[Page]) -> list[dict]:
    """Eligibility findings (one per row) and document findings (one per row with evidence)."""
    out = []
    heading: Line = table["heading"]
    for r in table["rows"]:
        page = pages[r.page - 1]
        criterion, requirement, evidence = r.text("criterion"), r.text("requirement"), r.text("evidence")
        line = next((l for l in page.lines if l.y0 >= heading.y0 or page.number != heading.page), None)
        quote = f"{r.number}. {criterion + ': ' if criterion else ''}{requirement}" + \
                (f" — Evidence: {evidence}" if evidence else "")
        src = SourceRef(pdf_page=r.page, printed_page=page.printed,
                        section=(line.section if line else heading.section), text=clean_text(quote),
                        ocr_conf=r.conf())
        flags = [f"low OCR confidence ({r.conf():.2f}): check this requirement against the PDF"] \
            if r.conf() is not None and r.conf() < 0.85 else []
        s = search_text(requirement)
        out.append({"category": categorize(f"{criterion} {requirement}", default="ELIG_LEGAL",
                                           allowed=ELIGIBILITY_CATEGORIES),
                    "kind": "mandatory", "summary": f"{criterion}: {requirement}" if criterion else requirement,
                    "data": {"number": r.number, "label": str(r.number), "criterion": criterion,
                             "requirement": requirement, "evidence": evidence,
                             "document_required": bool(evidence) or bool(re.search(r"certificate|evidence", s)),
                             "amounts": parse_money(requirement), "durations": parse_durations(requirement),
                             "minimums": parse_minimums(requirement), "pages": [r.page]},
                    "sources": [src], "flags": flags})
        if evidence:
            out.append({"category": "DOC_REQ", "kind": "mandatory", "summary": evidence,
                        "data": {"group": f"Proof for eligibility criterion {r.number}"
                                          f"{' (' + criterion + ')' if criterion else ''}",
                                 "document": evidence},
                        "sources": [src], "flags": []})
    return out
