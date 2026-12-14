"""Stage 6: rule-based detection (keywords and patterns, no LLM).

- `categorize`: picks a taxonomy category (plan.md §6) from keywords.
- `extract_facts`: single values stated anywhere in the document (bid security, validity, penalties, uptime ...).
  The same fact found in several places is later merged, and different values become a conflict finding.
- `find_candidates`: paragraphs that use requirement or rejection language, for later review / LLM stages.

Keyword lists are plain data so they can grow with every new tender (plan.md Appendix A).
"""
from __future__ import annotations

import re
from functools import partial

from .models import Paragraph, SourceRef
from .normalize import (WORD_NUMBERS, format_pkr, parse_datetimes, parse_durations, parse_money, parse_percent,
                        search_text)

CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "SECURITY": ["bid security", "bids security", "earnest money", "performance guarantee", "performance bank guarantee",
                 "bid securing declaration", "pay order", "bank guarantee", "call deposit"],
    "ELIG_FIN": ["turnover", "net worth", "financial statement", "bank statement", "account statement", "revenue",
                 "audited accounts", "financial capacity"],
    "ELIG_STAFF": ["staff", "employ", "personnel", "team members", "full-time", "key experts", "cvs"],
    "ELIG_TECH": ["similar", "implementation", "projects", "experience", "completed", "deployed",
                  "running successfully", "work order"],
    "ELIG_CERT": ["iso ", "iso-", "cmmi", "pec ", "certification", "accredit", "oem", "authorization letter"],
    "ELIG_STRUCT": ["joint venture", " jv", "consortium", "sub-contract", "subcontract"],
    "ELIG_LEGAL": ["registered", "registration", "secp", "ntn", "strn", "active taxpayer", " atl", "tax",
                   "legal presence", "blacklist", "litigation", "affidavit", "insolvent", "debarred"],
    "DISQUAL": ["rejected", "disqualified", "non-responsive", "not be entertained", "not be considered", "forfeit"],
    "DATES": ["deadline", "submission date", "opening", "pre-bid", "clarification date"],
    "COMMERCIAL": ["penalty", "liquidated damages", "payment", "invoice", "withholding tax", "contract value",
                   "change request", "man-day"],
    "TECH_COMPLIANCE": ["uptime", "disaster recovery", "failover", "rto", "rpo", "ldap", "audit trail", "encryption",
                        "data residency", "high availability", "integration", "urdu", "help-desk", "help desk"],
    "DOC_REQ": ["documents required", "submit", "provide documentary evidence", "certificate", "form "],
}
REQUIREMENT = re.compile(r"\b(shall|must|is required|are required|mandatory|at least|minimum|not less than|"
                         r"no less than|should)\b")
DISQUALIFY = re.compile(r"(rejected|disqualif|non-responsive|not be entertained|not be considered|forfeit)")
SENTENCE_SPLIT = re.compile(r"(?<=[.;])\s+(?=[A-Z•(])")


def categorize(text: str, default: str = "OTHER", allowed: tuple[str, ...] | None = None) -> str:
    s = f" {search_text(text)} "
    for category, words in CATEGORY_KEYWORDS.items():
        if allowed and category not in allowed:
            continue
        if any(w in s for w in words):
            return category
    return default


def sentences(text: str) -> list[str]:
    return [s.strip() for s in SENTENCE_SPLIT.split(text) if s.strip()]


def _src(p: Paragraph, text: str) -> SourceRef:
    return SourceRef(pdf_page=p.page, printed_page=p.printed, section=p.section, text=text, ocr_conf=p.ocr_conf)


def make_fact(key, category, value, display, source, standard: bool = False) -> dict:
    """standard=True: stated in standard text (e.g. Instructions to Bidders) that the data sheet overrides."""
    return {"key": key, "category": category, "value": value, "display": display, "source": source,
            "standard": standard}


def _number(digits: str | None, word: str | None) -> int | None:
    if digits:
        return int(digits)
    return WORD_NUMBERS.get((word or "").lower())


def extract_facts(paragraphs: list[Paragraph]) -> list[dict]:
    facts = []
    for p in paragraphs:
        _fact = partial(make_fact, standard=p.boilerplate)   # every fact from p records whether it is standard text
        for sent in sentences(p.text):
            s = search_text(sent)
            src = _src(p, sent)

            if not p.boilerplate:
                when = parse_datetimes(sent)
                if when and re.search(r"\b(submi\w*|deadline|closing)\b", s) and "clarification" not in s:
                    best = max(when, key=lambda d: len(d["iso"]))  # prefer the one with a time
                    facts.append(_fact("submission_deadline", "DATES", best["iso"],
                                       f"BID SUBMISSION DEADLINE: {best['raw']}", src))
                elif when and re.search(r"\b(opened|opening)\b", s):
                    best = max(when, key=lambda d: len(d["iso"]))
                    facts.append(_fact("bid_opening", "DATES", best["iso"], f"Bid opening: {best['raw']}", src))

            if "bid security" in s or "bids security" in s:
                money = parse_money(sent)
                pct = re.search(r"(\d+(?:\.\d+)?)\s*%\s*of the (?:bid|tender)", s)
                if money and "stamp paper" not in s:
                    v = money[0]["value"]
                    facts.append(_fact("bid_security_amount", "SECURITY", v, format_pkr(v), src))
                elif pct:
                    v = float(pct.group(1))
                    facts.append(_fact("bid_security_amount", "SECURITY", f"{v:g}% of bid value",
                                       f"{v:g}% of the bid value", src))
                elif not p.boilerplate and "not applicable" in s:
                    facts.append(_fact("bid_security_amount", "SECURITY", "not applicable",
                                       "Not applicable / Bid Securing Declaration", src))

            # the validity period itself — not periods counted from it ("30 days after the expiry of bid
            # validity", "valid for 28 days beyond ...") and not the validity of a security or guarantee
            if (not p.boilerplate and re.search(r"\b(bids?|proposals?)\b", s) and "valid" in s
                    and not re.search(r"security|guarantee|example|\bafter\b|beyond", s)):
                days = [d for d in parse_durations(sent) if d["unit"] == "day"]
                if days:
                    facts.append(_fact("bid_validity_days", "BID_RULES", days[0]["value"],
                                       f"Bid valid for {days[0]['value']} days", src))

            if not p.boilerplate and re.search(r"performance (?:bank )?guarantee", s) and "per day" not in s:
                pct = parse_percent(sent)
                if pct:
                    facts.append(_fact("performance_guarantee_pct", "SECURITY", pct[0],
                                       f"Performance guarantee {pct[0]:g}%", src))

            m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*per day", s)
            if m:
                cap = re.search(r"up to (?:the )?(\d+(?:\.\d+)?)\s*%", s)
                rate, limit = float(m.group(1)), float(cap.group(1)) if cap else None
                facts.append(_fact("delay_penalty", "COMMERCIAL", f"{rate:g}/day cap {limit:g}" if limit else
                                   f"{rate:g}/day", f"Late delivery penalty {rate:g}% per day" +
                                   (f", up to {limit:g}% of contract value" if limit else ""), src))

            m = re.search(r"(\d{2}(?:\.\d+)?)\s*%\s*uptime", s) or re.search(r"uptime[^.]{0,40}?(\d{2}(?:\.\d+)?)\s*%", s)
            if m:
                facts.append(_fact("uptime_pct", "TECH_COMPLIANCE", float(m.group(1)),
                                   f"Uptime SLA {float(m.group(1)):g}%", src))

            m = re.search(r"report[^.]*?within\s+(\d+)\s+weeks", s)
            if m:
                facts.append(_fact("as_is_report_weeks", "DATES", int(m.group(1)),
                                   f"As-is / study report due within {m.group(1)} weeks of award", src))

            m = re.search(r"(?:not exceed|within|maximum of)[^.]{0,60}?(\d+)\s+months", s)
            if m and "complet" in s:
                facts.append(_fact("completion_max_months", "DATES", int(m.group(1)),
                                   f"Completion within {m.group(1)} months", src))

            if re.search(r"\bsign", s) and "within" in s and ("contract" in s or "agreement" in s):
                days = [d for d in parse_durations(sent) if d["unit"] == "day"]
                if days:
                    facts.append(_fact("contract_signing_days", "DATES", days[0]["value"],
                                       f"Contract to be signed within {days[0]['value']} days", src))

            m = re.search(r"\b(?:(\d+)|(" + "|".join(WORD_NUMBERS) + r"))\b(?:\s*\((\d+)\))?[\s-]*years?\s+on-?\s*site "
                          r"support", s)
            if m:
                n = _number(m.group(3) or m.group(1), m.group(2))
                if n:
                    facts.append(_fact("onsite_support_years", "COMMERCIAL", n, f"On-site support for {n} years", src))
    return facts


def find_candidates(paragraphs: list[Paragraph], skip_sections: set[str]) -> list[dict]:
    """Paragraphs with requirement or rejection language, outside the sections a profile already parsed."""
    out = []
    for p in paragraphs:
        if p.section in skip_sections or len(p.text) < 25:
            continue
        s = search_text(p.text)
        disqualify = bool(DISQUALIFY.search(s))
        if not (disqualify or REQUIREMENT.search(s)):
            continue
        out.append({
            "category": "DISQUAL" if disqualify else categorize(p.text),
            "disqualification": disqualify,
            "boilerplate": p.boilerplate,
            "section": p.section,
            "pdf_page": p.page,
            "printed_page": p.printed,
            "text": p.text,
        })
    return out
