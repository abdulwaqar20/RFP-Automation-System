"""Forms the bidder signs and submits with the bid: affidavits, integrity pacts, undertakings, declarations.

Standard bidding documents end with sample forms. Most are for the winner only (contract, performance security), but
an affidavit, an integrity pact or an undertaking is signed by every bidder. A form is recognised by its title at the
top of a page; table-of-contents lines ("Integrity Pact ....... 101") are skipped. The text below the title (up to the
signature block) is kept as the quote, so the bidder sees what they would be declaring.
"""
from __future__ import annotations

import re

from .models import Page, SourceRef
from .normalize import clean_text, readable_text

TITLE = re.compile(r"^(?:form\s+[\w-]+\s*[:.-]\s*)?(affidavit|integrity\s+pact|undertaking|declaration)\b[^.]{0,70}$",
                   re.I)
LEADER = re.compile(r"\.{4,}|…{2,}|\s\d{1,3}$")
SIGNATURE = re.compile(r"^(?:yours (?:sincerely|faithfully)|authori[sz]ed signature|signature|name of firm|witness)",
                       re.I)
MAX_TITLE_WORDS = 8
STAMP = re.compile(r"stamp paper(?: of)?\s*(?:pkr|rs\.?)?\s*([\d,]+)", re.I)


def _is_title(text: str) -> bool:
    text = text.strip()
    return bool(TITLE.match(text)) and not LEADER.search(text) and len(text.split()) <= MAX_TITLE_WORDS


def find(pages: list[Page]) -> list[dict]:
    """One entry per form title; when a title repeats (a divider page, then the form), the page with text wins."""
    best: dict[str, dict] = {}
    for page in pages:
        top = sorted(page.lines, key=lambda l: l.y0)[:5]
        title = next((l for l in top if _is_title(l.text)), None)
        if title is None:
            continue
        kind = re.sub(r"\s+", " ", TITLE.match(title.text.strip()).group(1).lower())
        name = readable_text(title.text.strip())
        body = []
        for line in sorted(page.lines, key=lambda l: l.y0):
            if line.y0 <= title.y0:
                continue
            if SIGNATURE.match(line.text.strip()):
                break
            body.append(line.text)
        text = readable_text(" ".join(body))
        stamp = STAMP.search(text)
        confs = [l.conf for l in page.lines if l.conf is not None]
        form = {"kind": kind, "title": name, "page": page.number, "printed": page.printed,
                "stamp_paper": stamp.group(1).replace(",", "") if stamp else None, "length": len(text),
                "source": SourceRef(pdf_page=page.number, printed_page=page.printed, section=title.section,
                                    text=clean_text(f"{name}: {text}")[:900], ocr_conf=min(confs) if confs else None)}
        if name.lower() not in best or form["length"] > best[name.lower()]["length"]:
            best[name.lower()] = form
    return sorted(best.values(), key=lambda f: f["page"])


def covered(kind: str, texts: list[str]) -> bool:
    """True when the RFP's document list or eligibility criteria already mention this kind of form."""
    words = {"affidavit": r"affidavit", "integrity pact": r"integrity\s+pact", "undertaking": r"undertaking",
             "declaration": r"declaration"}[kind]
    return any(re.search(words, t, re.I) for t in texts)


def findings(forms: list[dict], existing: list[dict]) -> list[dict]:
    """Document findings for forms not already in the RFP's document list or eligibility criteria."""
    texts = [f["summary"] for f in existing if f["category"] == "DOC_REQ"] + \
            [f["data"].get("requirement", "") + " " + f["data"].get("evidence", "")
             for f in existing if "requirement" in f["data"]]
    out = []
    for form in forms:
        if covered(form["kind"], texts):
            continue
        page = form["printed"] or form["page"]
        stamp = f" on PKR {int(form['stamp_paper']):,} stamp paper" if form["stamp_paper"] else ""
        out.append({"category": "DOC_REQ", "kind": "mandatory", "summary": f"{form['title']}{stamp}",
                    "data": {"group": f"Form to sign and submit with the bid (page {page})", "document": form["title"],
                             "form": form["kind"]},
                    "sources": [form["source"]], "flags": []})
    return out
