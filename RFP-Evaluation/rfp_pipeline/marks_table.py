"""Technical marks laid out as "S#. | Evaluation Criteria | Weightage" tables with "NN Marks" per row, one table per
lot (HEMIS, AJ&K). Used only when the template profile found no scored criteria."""
from __future__ import annotations

import re

from .models import Line, Page, SourceRef
from .normalize import clean_text, readable_text

MARKS = re.compile(r"(\d+(?:\.\d+)?)\s*Marks?\b", re.I)
TOTAL = re.compile(r"^Total\s+(\d+)\s*Marks?", re.I)
PASSING = re.compile(r"at least\s+(\d+)\s+marks", re.I)
LOT = re.compile(r"\bLot[-\s]?([IVX]+|\d+)\b", re.I)


def _rows(lines: list[Line]) -> list[list[Line]]:
    rows: list[list[Line]] = []
    for line in sorted(lines, key=lambda l: (l.y0, l.x0)):
        if rows and abs(rows[-1][0].y0 - line.y0) <= 3:
            rows[-1].append(line)
        else:
            rows.append([line])
    return [sorted(r, key=lambda l: l.x0) for r in rows]


def _header(row: list[Line]) -> bool:
    texts = [l.text.strip().lower() for l in row]
    return any(t.startswith(("s#", "s. no", "sr")) for t in texts) and "weightage" in texts


def read(pages: list[Page]) -> list[dict]:
    """[{"lot", "total", "passing", "first": Line, "criteria": [{"title", "marks", "breakdown", "first"}]}]"""
    flat = [(p, row) for p in pages for row in _rows(p.lines)]
    tables, i = [], 0
    while i < len(flat):
        page, row = flat[i]
        if not _header(row):
            i += 1
            continue
        number_x = row[0].x0
        above = [r for p, r in flat[max(0, i - 6):i] if p is page]
        lot = next((m.group(0) for r in reversed(above) for l in r if (m := LOT.search(l.text))), None)
        table = {"lot": lot, "total": None, "passing": None, "first": row[0], "criteria": []}
        i += 1
        while i < len(flat) and flat[i][0].number <= page.number + 3:
            row = flat[i][1]
            i += 1
            if _header(row):
                continue
            total = next((m for l in row if (m := TOTAL.match(l.text))), None)
            if total:
                table["total"] = float(total.group(1))
                break
            first = row[0]
            if re.fullmatch(r"\d{1,2}", first.text) and first.x0 < number_x + 10:
                text = " ".join(l.text for l in row[1:])
                marks = MARKS.search(text)
                if marks:
                    title = clean_text(MARKS.sub("", text)).split(":")[0]
                    table["criteria"].append({"title": title, "marks": float(marks.group(1)), "breakdown": [],
                                              "first": first})
                    continue
            if not table["criteria"]:
                continue
            c = table["criteria"][-1]
            numbered = bool(re.fullmatch(r"\d+\.\d+", first.text))
            text = " ".join(l.text for l in (row[1:] if numbered else row))
            if not c["breakdown"] and text.startswith("&"):
                c["title"] += " " + text
            elif numbered or text.startswith("•") or not c["breakdown"]:
                c["breakdown"].append(text)
            else:
                c["breakdown"][-1] += " " + text
        after = " ".join(l.text for _, r in flat[i:i + 8] for l in r)
        if m := PASSING.search(after):
            table["passing"] = float(m.group(1))
        if table["total"] is not None and len(table["criteria"]) >= 2:
            tables.append(table)
    return tables


SUB = re.compile(r"\s(?=\d\.\d\s+[A-Z])")
EQ_MARKS = re.compile(r"=\s*(\d+)\s*Marks?\b", re.I)
PER_UNIT = re.compile(r"(\d+)\s*Marks? for each\s+([\w/ -]+?),\s*max\s+(\d+)\s+[\w/ -]+?=\s*(\d+)\s*Marks", re.I)
TITLE_MARKS = re.compile(r"[-–(]\s*(\d+)\s*Marks?\)?", re.I)
YEAR_SLAB = re.compile(r"^•\s*(\d+)\s*[–-]\s*(\d+)\s*years?\b.*?=\s*(\d+)\s*Marks?", re.I)


def parts_of(breakdown: list[str], max_marks: float) -> list[dict]:
    """"3.1 Similar Completed Projects ... • 03 Marks for each project, max 5 projects = 15 Marks" -> sub-items with
    their own marks. Empty unless the sub-items add up exactly to the criterion's marks (never guess marks)."""
    text = " ".join(breakdown)
    segments = [s for s in SUB.split(" " + text) if re.match(r"\s*\d\.\d\s", s)]
    out = []
    for seg in segments:
        seg = seg.strip()
        number, rest = seg.split(None, 1)
        head, *bullets = re.split(r"\s•\s*|^•\s*", rest)
        name = re.split(r":| [-–] \d+ Marks|\(\d+ Marks\)", head)[0].strip()
        per_unit = PER_UNIT.search(rest)
        title_marks = TITLE_MARKS.search(head)
        bullets = [b.strip() for b in bullets if b.strip()]
        if per_unit:
            marks = float(per_unit.group(4))
        elif title_marks:
            marks = float(title_marks.group(1))
        else:
            marks = float(sum(int(m) for b in bullets for m in EQ_MARKS.findall(b)))
        out.append({"id": number, "name": name, "marks": marks, "bullets": bullets,
                    "per_unit": {"each": float(per_unit.group(1)), "max_count": int(per_unit.group(3)),
                                 "what": per_unit.group(2).strip()} if per_unit else None})
    return out if out and sum(p["marks"] for p in out) == max_marks else []


def year_slabs(breakdown: list[str], max_marks: float) -> list[dict]:
    """"• 5–7 years relevant experience = 03 Marks" -> slabs, when every line is one and the best one is the max."""
    slabs = []
    for b in breakdown:
        m = YEAR_SLAB.match(b.strip())
        if not m:
            return []
        slabs.append({"condition": clean_text(b.lstrip("• ")), "points": float(m.group(3)),
                      "range": {"min": float(m.group(1)), "max": float(m.group(2))}})
    return slabs if slabs and max(s["points"] for s in slabs) == max_marks else []


def findings(tables: list[dict], pages: list[Page]) -> list[dict]:
    def src(line: Line, text: str) -> SourceRef:
        return SourceRef(pdf_page=line.page, printed_page=pages[line.page - 1].printed, section=line.section,
                         text=clean_text(text), ocr_conf=line.conf)

    out, number = [], 0
    for t in tables:
        marks_sum = sum(c["marks"] for c in t["criteria"])
        checks = {"criteria_sum_to_technical_marks": marks_sum == t["total"]}
        flags = [f"validation failed: {k}" for k, ok in checks.items() if not ok]
        label = f"{t['lot']}: " if t["lot"] else ""
        passing = f", passing {t['passing']:g}" if t["passing"] is not None else ""
        out.append({"category": "EVAL_METHOD", "kind": "informational",
                    "summary": f"{label}technical marks {t['total']:g}{passing}",
                    "data": {"lot": t["lot"], "technical_marks": t["total"], "passing_marks": t["passing"],
                             "criteria_marks_total": marks_sum, "checks": checks},
                    "sources": [src(t["first"], f"{label}Total {t['total']:g} Marks")], "flags": flags})
        for c in t["criteria"]:
            number += 1
            body = readable_text(c["title"])
            out.append({"category": "EVAL_TECH", "kind": "scored", "summary": f"{label}{body}",
                        "data": {"number": number, "lot": t["lot"], "criterion": f"{label}{body}",
                                 "max_marks": c["marks"], "breakdown": [readable_text(x) for x in c["breakdown"]],
                                 "assessment": None, "document_required": False, "slabs": year_slabs(c["breakdown"], c["marks"]),
                                 "parts": parts_of(c["breakdown"], c["marks"]),
                                 "scored_by": "committee judgement" if not year_slabs(c["breakdown"], c["marks"]) else "slabs", "amounts": [], "minimums": [],
                                 "pages": [c["first"].page]},
                        "sources": [src(c["first"], f"{body} {c['marks']:g} Marks " + " ".join(c["breakdown"]))],
                        "flags": []})
    return out