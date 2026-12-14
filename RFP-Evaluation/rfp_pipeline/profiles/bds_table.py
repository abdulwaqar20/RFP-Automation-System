"""Profile for bidding documents whose Bid Data Sheet is a two-column table: "ITB 16.1 | Bid validity period: 45 days".

Used by many Pakistani standard bidding documents (Sindh SPPRA, PPRA goods/services, World Bank style). The left
column holds the clause the entry amends (ITB / GCC / SCC x.y), the right column the tender-specific value. Rows are
rebuilt from positions, so it works on OCR'd scans too. Qualification requirements listed as a) b) c) inside an entry
become eligibility criteria; values such as bid security, validity, deadline and opening become facts that outrank
the standard ITB text (plan.md stage 9).
"""
from __future__ import annotations

import re

from ..models import Line, Page, Section, SourceRef
from ..normalize import (clean_text, format_pkr, parse_datetimes, parse_durations, parse_minimums, parse_money,
                         parse_percent, readable_text, search_text)
from ..rules import categorize

NAME = "BDS_TABLE"
PARSED_SECTIONS = ("data sheet",)
LABEL = re.compile(r"^(?:ITB|GCC|SCC|BDS|ITC|IC|GC|SC)\s*\d+(?:\.\d+)*(?:\s*\(\s*[a-z]\s*\))?", re.I)
ITEM = re.compile(r"^\(?([a-hA-H]|[ivx]{1,4}|\d{1,2})\s*[).?:]\s*|^([a-hA-H])\s+(?=[A-Z])")
SUBJECT = re.compile(r"^(?:the\s+)?(?:firm|bidder|company|applicant|consultant|contractor|supplier|vendor)s?\s+"
                     r"(?:must|shall|should)\b", re.I)
ELIGIBILITY_CATEGORIES = ("SECURITY", "ELIG_FIN", "ELIG_STAFF", "ELIG_TECH", "ELIG_CERT", "ELIG_STRUCT",
                          "ELIG_LEGAL")


def _labels(page: Page) -> list[Line]:
    return [l for l in page.lines if LABEL.match(l.text) and l.x0 < page.width * 0.3]


def detect(cleanup: dict, pages: list[Page]) -> bool:
    return sum(len(_labels(p)) for p in pages) >= 5


class Extractor:
    def __init__(self, pages: list[Page], sections: list[Section]):
        self.pages, self.sections = pages, sections
        self.findings: list[dict] = []
        self.facts: list[dict] = []
        self.warnings: list[str] = []

    def _src(self, line: Line, text: str, conf: float | None = None) -> SourceRef:
        return SourceRef(pdf_page=line.page, printed_page=self.pages[line.page - 1].printed, section=line.section,
                         text=clean_text(text), ocr_conf=conf if conf is not None else line.conf)

    def _fact(self, key, category, value, display, src) -> None:
        self.facts.append({"key": key, "category": category, "value": value, "display": display, "source": src,
                           "standard": False})

    def _add(self, category, kind, summary, data, sources, flags=None) -> None:
        self.findings.append({"category": category, "kind": kind, "summary": summary, "data": data,
                              "sources": sources, "flags": flags or []})

    # ---- rows ----------------------------------------------------------------------------------------------
    def entries(self) -> list[dict]:
        out: list[dict] = []
        for page in self.pages:
            labels = sorted(_labels(page), key=lambda l: l.y0)
            if len(labels) < 2:
                continue
            previous = out[-1] if out else None   # an entry from an earlier page may continue at the top of this one
            page_entries = []
            for label in labels:   # all labels first: a value row can sit slightly above its own label
                rest = LABEL.sub("", label.text).strip(" :-")
                e = {"clause": LABEL.match(label.text).group(0).strip(), "lines": [], "first": label}
                if rest:  # label and value merged on one row
                    e["lines"].append(Line(**{**label.__dict__, "text": rest}))
                page_entries.append(e)
            content_x = max(l.x1 for l in labels) - 5
            for line in sorted(page.lines, key=lambda l: (l.y0, l.x0)):
                if line in labels or line.x0 < content_x or self._is_heading(line, page):
                    continue
                above = [e for e in page_entries if e["first"].y0 <= line.y0 + 6]
                owner = above[-1] if above else previous
                if owner is not None:
                    owner["lines"].append(line)
            out.extend(page_entries)
        for e in out:
            e["text"] = readable_text(" ".join(l.text for l in e["lines"]))
        return [e for e in out if e["text"]]

    @staticmethod
    def _is_heading(line: Line, page: Page) -> bool:
        """Group titles centred in the value column ("Bid Evaluation", "Contract Award")."""
        t = line.text.strip()
        return (len(t) < 40 and len(t.split()) <= 5 and line.x0 > page.width * 0.4 and not t.endswith((".", ":"))
                and t[:1].isupper() and not re.search(r"\d", t))

    # ---- run -----------------------------------------------------------------------------------------------
    def run(self) -> None:
        entries = self.entries()
        if not entries:
            self.warnings.append("Bid Data Sheet table not found")
            return
        evaluation = []
        for e in entries:
            s = search_text(e["text"])
            src = self._src(e["first"], f"{e['clause']}: {e['text']}",
                            min((l.conf for l in e["lines"] if l.conf is not None), default=None))
            if re.search(r"qualification|eligib", s) and len(e["lines"]) > 1:
                self._qualification(e)
            if re.search(r"bid security|bid bond|earnest money", s):
                money, pct = parse_money(e["text"]), parse_percent(e["text"])
                if money:
                    self._fact("bid_security_amount", "SECURITY", money[0]["value"], format_pkr(money[0]["value"]), src)
                elif pct and not re.search(r"performance (?:security|guarantee)", s):
                    self._fact("bid_security_amount", "SECURITY", f"{pct[0]:g}% of bid value",
                               f"{pct[0]:g}% of the bid value", src)
            if re.search(r"validity", s) and not re.search(r"security|guarantee|after|beyond", s):
                days = [d for d in parse_durations(e["text"]) if d["unit"] == "day"]
                if days:
                    self._fact("bid_validity_days", "BID_RULES", days[0]["value"],
                               f"Bid valid for {days[0]['value']} days", src)
            when = parse_datetimes(e["text"])
            if when and re.search(r"deadline|submission", s) and "opening" not in s:
                best = max(when, key=lambda d: len(d["iso"]))
                self._fact("submission_deadline", "DATES", best["iso"], f"BID SUBMISSION DEADLINE: {best['raw']}", src)
            elif when and re.search(r"opening", s):
                best = max(when, key=lambda d: len(d["iso"]))
                self._fact("bid_opening", "DATES", best["iso"], f"Bid opening: {best['raw']}", src)
            m = re.search(r"(?:IFB|RFP|tender|bid)\s*title(?:\s*and\s*number)?\s*:\s*(.+?)\.?\s*(?:\(([^)]+)\))?\s*$",
                          e["text"], re.I)
            if m:
                self._fact("subject", "OTHER", m.group(1).strip(), m.group(1).strip(), src)
                if m.group(2):
                    self._fact("contract_id", "OTHER", m.group(2).strip(),
                               f"Tender / contract reference: {m.group(2).strip()}", src)
            m = re.search(r"number of copies\s*:?\s*(.+)", e["text"], re.I)
            if m:
                self._fact("copies", "BID_RULES", m.group(1).strip(), f"Copies to submit: {m.group(1).strip()}", src)
            m = re.search(r"address\s*for\s*bid\s*submission\s*:?\s*(\S+)", e["text"], re.I)
            if m:
                self._fact("submission_mode", "BID_RULES", m.group(1), f"Submit bids at: {m.group(1)}", src)
            if re.search(r"performance (?:security|guarantee)", s) and parse_percent(e["text"]):
                pct = parse_percent(e["text"])[0]
                self._fact("performance_guarantee_pct", "SECURITY", pct, f"Performance guarantee {pct:g}%", src)
            if re.search(r"joint venture|\bjv\b|consortium", s) and re.search(r"not (?:be )?(?:allowed|permitted|"
                                                                               r"applicable)", s):
                self._fact("jv_allowed", "ELIG_STRUCT", False, "JV / consortium NOT allowed — bid alone", src)
            if re.search(r"evaluat", s) and re.search(r"lowest|net price|criteria|marks|qcbs|least cost", s):
                evaluation.append((e, src))
        if evaluation:
            text = " ".join(e["text"] for e, _ in evaluation)
            lowest = re.search(r"lowest|net price|least cost", search_text(text))
            self._add("EVAL_METHOD", "informational",
                      ("Lowest evaluated bid: " if lowest else "Evaluation: ") + text[:300],
                      {"method": "lowest evaluated bid" if lowest else None, "text": text},
                      [src for _, src in evaluation])
        self._add("OTHER", "informational", f"Bid Data Sheet: {len(entries)} entries",
                  {"bds_entries": [{"clause": e["clause"], "text": e["text"], "pdf_page": e["first"].page}
                                   for e in entries]},
                  [self._src(entries[0]["first"], entries[0]["text"])])

    def _qualification(self, e: dict) -> None:
        items: list[dict] = []
        notes: list[str] = []
        first_x = None
        for line in e["lines"]:
            m = ITEM.match(line.text)
            # OCR sometimes drops the "c)" marker: a new "The firm must ..." sentence after a finished item still
            # starts a new item
            restart = (not m and items and items[-1]["text"].rstrip().endswith(".") and SUBJECT.match(line.text))
            if (m and (first_x is None or line.x0 <= first_x + 8)) or restart:
                first_x = first_x if first_x is not None else line.x0
                label = (m.group(1) or m.group(2)).lower() if m else chr(ord(items[-1]["label"][0]) + 1)
                items.append({"label": label, "lines": [line], "text": line.text[m.end():].strip() if m else line.text})
            elif re.match(r"^note\s*:", line.text, re.I):
                notes.append(line.text)
            elif items:
                items[-1]["lines"].append(line)
                items[-1]["text"] += " " + line.text
        for n, item in enumerate(items, 1):
            req = readable_text(item["text"])
            s = search_text(req)
            conf = min((l.conf for l in item["lines"] if l.conf is not None), default=None)
            src = self._src(item["lines"][0], " ".join(l.text for l in item["lines"]), conf)
            flags = [f"low OCR confidence ({conf:.2f}): check this requirement against the PDF"] \
                if conf is not None and conf < 0.85 else []
            self._add(categorize(req, default="ELIG_LEGAL", allowed=ELIGIBILITY_CATEGORIES), "mandatory", req, {
                "number": n, "label": item["label"], "clause": e["clause"], "requirement": req,
                "document_required": bool(re.search(r"certificate|evidence|statement|proof|copies|provided", s)),
                "amounts": parse_money(req), "durations": parse_durations(req), "minimums": parse_minimums(req),
                "notes": [readable_text(x) for x in notes], "pages": sorted({l.page for l in item["lines"]}),
            }, [src], flags)
