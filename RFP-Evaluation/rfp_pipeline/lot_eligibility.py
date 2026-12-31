"""Eligibility written as numbered items under "Qualification Requirements / Eligibility Criteria (Lot-I)", one list
per lot, with the lot's bid security amounts in the invitation (HEMIS, AJ&K). Used only when the template profile
found no eligibility criteria."""
from __future__ import annotations

import re
from pathlib import Path

import pymupdf

from .criteria_table import Word, _words
from .models import Line, Page, SourceRef
from .normalize import clean_text, format_pkr, readable_text

HEADING = re.compile(r"Eligibility Criteria\s*\(\s*(Lot[-\s]?(?:[IVX]+|\d+))\s*\)", re.I)
ITEM = re.compile(r"^(\d{1,2})\.\s+(.*)")
TITLE = re.compile(r"^(.*?)\s*[-–]\s*\d+\s*Marks?\s*(.*)$", re.I | re.S)
END = re.compile(r"Technical Evaluation Criteria|Marks Distribution", re.I)
# the agency's own rights, printed between items: not something the bidder has to meet
RESERVES = re.compile(r"\s*The Procuring Agency reserves the right.*", re.I | re.S)
AMOUNT = re.compile(r"\b(Lot[-\s]?(?:[IVX]+|\d+))\s*=\s*Rs\.?\s*([\d.]+)\s*M\b", re.I)


def _src(line: Line, text: str, pages: list[Page]) -> SourceRef:
    return SourceRef(pdf_page=line.page, printed_page=pages[line.page - 1].printed, section=line.section,
                     text=clean_text(text), ocr_conf=line.conf)


def _column_rows(doc, page: Page, left: float) -> list[tuple[str, Word]]:
    """Text rows of the criteria column only. Built from words: the clause column on the left is printed so close
    that a line can run across both."""
    words = sorted(_words(doc, page), key=lambda w: (w.y0, w.x0))
    rows: list[list[Word]] = []
    for w in words:
        if rows and abs(rows[-1][0].y0 - w.y0) <= 3:
            rows[-1].append(w)
        else:
            rows.append([w])
    out = []
    for r in rows:
        r = sorted(r, key=lambda w: w.x0)
        full = " ".join(w.text for w in r)
        mine = [w for w in r if w.x0 >= left]
        # the heading of the marks table sits left of the column: it ends the list, whatever the column holds
        out.append((" ".join(w.text for w in mine) if not END.search(full) else full, (mine or r)[0]))
    return out


def criteria(pdf: str | Path, pages: list[Page]) -> list[dict]:
    out, number = [], 0
    doc = pymupdf.open(pdf)
    try:
        for start, page in enumerate(pages):
            for heading in page.lines:
                lot = HEADING.search(heading.text)
                if not lot:
                    continue
                items: list[dict] = []
                ended = False
                for current in pages[start:start + 4]:
                    for text, word in _column_rows(doc, current, heading.x0 - 10):
                        if current is page and word.y0 <= heading.y0 + 3:
                            continue
                        if END.search(text):
                            ended = True
                            break
                        m = ITEM.match(text)
                        if m and int(m.group(1)) == len(items) + 1:
                            first = Line(page=current.number, x0=word.x0, y0=word.y0, x1=word.x0, y1=word.y0,
                                         text=text, size=heading.size, bold=False, section=heading.section)
                            items.append({"first": first, "lines": [m.group(2)]})
                        elif items:
                            items[-1]["lines"].append(text)
                    if ended:
                        break
                number = _add(out, items, lot.group(1), number, pages)
    finally:
        doc.close()
    return out


def _add(out: list[dict], items: list[dict], name: str, number: int, pages: list[Page]) -> int:
    for item in items:
        text = RESERVES.sub("", " ".join(item["lines"]))
        m = TITLE.match(text)
        title, body = (m.group(1), m.group(2)) if m else (item["lines"][0], text)
        title, body = readable_text(title), readable_text(body)
        number += 1
        out.append({"category": "ELIG_LEGAL", "kind": "mandatory", "summary": f"{name}: {title}",
                    "data": {"number": number, "lot": name, "criterion": title,
                             "requirement": f"{title}: {body}", "document_required": True, "amounts": [],
                             "durations": [], "minimums": [], "pages": [item["first"].page]},
                    "sources": [_src(item["first"], f"{title}. {body}", pages)], "flags": []})
    return number


def bid_security(pages: list[Page], lots: set[str]) -> dict | None:
    """The fact "Lot-I = Rs. 0.650 M" from the first package of the "Bid Security (million)" table."""
    for page in pages:
        if not any(re.search(r"bid security\s*\(million\)", l.text, re.I) for l in page.lines):
            continue
        found: dict[str, tuple[float, Line]] = {}
        for line in sorted(page.lines, key=lambda l: (l.y0, l.x0)):
            for lot, value in AMOUNT.findall(line.text):
                if lot in found:   # the next package starts again at Lot-I
                    break
                found[lot] = (float(value) * 1_000_000, line)
            else:
                continue
            break
        mine = {k: v for k, v in found.items() if k in lots}
        if mine:
            text = ", ".join(f"{k} {format_pkr(v)}" for k, (v, _) in mine.items())
            first = next(iter(mine.values()))[1]
            return {"key": "bid_security_amount", "category": "SECURITY", "value": text, "display": text,
                    "source": _src(first, f"Bid Security: {text}", pages), "standard": False}
    return None