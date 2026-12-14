"""Turns the many ways tenders write numbers into comparable values (Stage 8).

Pakistani tender conventions handled here: PKR / Rs. / Rupees, "1800000 PKR", "/-" suffixes, Million / Lakh /
Lac / Crore units, numbers written as words with the digits in brackets ("one hundred and eighty (180) days"),
and EPADS date formats ("Tuesday, October 6, 2026 11:00 AM").

Verbatim text is never changed: these functions only read it. `search_text` makes a separate, normalized copy
that is used for rule matching only.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime

UNITS = {
    "thousand": 1e3, "k": 1e3,
    "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5,
    "million": 1e6, "mn": 1e6, "m": 1e6,
    "crore": 1e7, "crores": 1e7, "cr": 1e7,
    "billion": 1e9, "bn": 1e9,
}
_UNIT = r"(million|mn|billion|bn|crores?|cr|lakhs?|lacs?|thousand|m|k)"
_NUM = r"(\d[\d,]*(?:\.\d+)?)"
_CURRENCY = r"(?:PKR|Pak(?:istani)?\s+Rupees|Rs\.?|Rupees)"
MONEY_BEFORE = re.compile(rf"{_CURRENCY}\s*{_NUM}\s*{_UNIT}?\b(?:\s*/-)?", re.I)
MONEY_AFTER = re.compile(rf"{_NUM}\s*{_UNIT}?\s*(?:PKR|Rupees)\b", re.I)
PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
DURATION = re.compile(r"\(?(\d+)\)?\s*(?:calendar\s+)?(year|month|week|day)s?\b", re.I)

WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "ninety": 90,
}
WORD_DURATION = re.compile(r"\b(" + "|".join(WORD_NUMBERS) + r")\s+(year|month|week|day)s?\b", re.I)

# Words that PDF line-wrapping glues together in EPADS tables, and common spelling variants. Only used to make
# rule matching robust; the verbatim text keeps the original spelling.
GLUE_FIXES = [
    (re.compile(r"\bAI(?=[a-z]{3,})"), "AI "),          # "AIrelated" -> "AI related"
    (re.compile(r"\batleast\b", re.I), "at least"),
    (re.compile(r"(?<=[a-z]{4})that\b"), " that"),       # "indicatingthat" -> "indicating that"
    (re.compile(r"\bthat(?=[a-z]{4,})"), "that "),        # "thatsuffice" -> "that suffice"
    (re.compile(r"\bbe(?=declaration)"), "be "),          # "bedeclaration" -> "be declaration"
]


def clean_text(text: str) -> str:
    """Normalizes whitespace and invisible characters; keeps every visible character."""
    text = text.replace("\xa0", " ").replace("​", "").replace("﻿", "")
    return re.sub(r"\s+", " ", text).strip()


SHORT_WORDS = set("a i an as at be by do if in is it no of on or so to up we all and any are but can for has its "
                  "may not off one our out per six ten the two was who".split())
_TOKEN = re.compile(r"^([^A-Za-z]*)([A-Za-z][A-Za-z']*[A-Za-z])([^A-Za-z]*)$")


def _split_glued(word: str) -> str:
    """"Governmentof" -> "Government of", "DEVELOPMENTANDDEPLOYMENT" -> "DEVELOPMENT AND DEPLOYMENT".
    Only when every piece is a known word and short pieces are common function words, so unknown words
    ("Affectees", "SFEHRP") are left alone."""
    if len(word) < 6 or "'" in word:
        return word
    import wordninja  # loaded only when OCR text needs it
    costs = wordninja.DEFAULT_LANGUAGE_MODEL._wordcost
    low = word.lower()
    if low in costs:
        return word
    parts = wordninja.split(low)
    if len(parts) < 2 or any(p not in costs or (len(p) <= 3 and p not in SHORT_WORDS) for p in parts):
        return word
    out, i = [], 0
    for p in parts:  # put the original letters (and their case) back
        out.append(word[i:i + len(p)])
        i += len(p)
    return " ".join(out)


def fix_ocr_digits(text: str) -> str:
    """OCR reads 0 as O and 1 as l/I inside numbers: "(O2)" -> "(02)", "1O0" -> "100". Only touches tokens that
    already contain a digit, so words are never changed."""
    def fix(m: re.Match) -> str:
        token = m.group(0)
        if not re.search(r"\d", token):
            return token
        return token.translate(str.maketrans({"O": "0", "o": "0", "l": "1", "I": "1"}))
    return re.sub(r"(?<![A-Za-z])\(?[0-9OolI]{2,}\)?(?![A-Za-z])", fix, text)


def repair_spaces(text: str) -> str:
    """Restores spaces that OCR dropped: at lower->Upper boundaries ("ofSindhFlood") and inside run-together words.
    Also fixes letters misread inside numbers."""
    # RapidOCR's model also reads Chinese and sometimes returns full-width punctuation ("b？The", "（"): NFKC maps
    # those to plain ASCII
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", fix_ocr_digits(clean_text(text)))
    tokens = []
    for token in text.split(" "):
        m = _TOKEN.match(token)
        tokens.append(f"{m.group(1)}{_split_glued(m.group(2))}{m.group(3)}" if m else token)
    return " ".join(tokens)


def readable_text(text: str) -> str:
    """Copy for display in summaries: glued words split ("indicatingthat" -> "indicating that"), case kept.
    Source quotes always keep the verbatim text."""
    text = clean_text(text)
    for pattern, repl in GLUE_FIXES:
        text = pattern.sub(repl, text)
    return re.sub(r"\(\d+\)(?=[A-Za-z])", lambda m: m.group(0) + " ", text)   # "three (3)years" -> "three (3) years"


def search_text(text: str) -> str:
    """Lowercased copy with glued words split, used only for rule matching."""
    text = re.sub(r"[‐-―−]", "-", clean_text(text))   # non-breaking and other dashes -> "-"
    for pattern, repl in GLUE_FIXES:
        text = pattern.sub(repl, text)
    return text.lower()


def _to_number(raw: str) -> float:
    return float(raw.replace(",", ""))


def parse_money(text: str) -> list[dict]:
    """All PKR amounts in the text, in order: [{"value": 150000000.0, "currency": "PKR", "raw": "PKR 150 million"}]."""
    found: list[tuple[int, int, dict]] = []
    for pattern in (MONEY_BEFORE, MONEY_AFTER):
        for m in pattern.finditer(text):
            if any(s < m.end() and m.start() < e for s, e, _ in found):
                continue  # already matched by the other pattern
            unit = (m.group(2) or "").lower()
            value = _to_number(m.group(1)) * UNITS.get(unit, 1)
            found.append((m.start(), m.end(), {"value": value, "currency": "PKR", "raw": clean_text(m.group(0))}))
    return [item for _, _, item in sorted(found, key=lambda f: f[0])]


def parse_percent(text: str) -> list[float]:
    return [float(m.group(1)) for m in PERCENT.finditer(text)]


def parse_durations(text: str) -> list[dict]:
    """[{"value": 3, "unit": "year", "raw": "three (3) years"}]; digits win over words when both are present."""
    out, spans = [], []
    for m in DURATION.finditer(text):
        out.append({"value": int(m.group(1)), "unit": m.group(2).lower(), "raw": m.group(0).strip()})
        spans.append((m.start(), m.end()))
    for m in WORD_DURATION.finditer(text):
        if any(s <= m.end() + 5 and m.start() <= e for s, e in spans):
            continue  # "three (3) years": the digit form was already taken
        out.append({"value": WORD_NUMBERS[m.group(1).lower()], "unit": m.group(2).lower(), "raw": m.group(0)})
    return out


def parse_minimums(text: str) -> list[dict]:
    """Numeric minimums such as "a minimum of 16 full-time staff" or "at least three (3)"."""
    out = []
    pattern = re.compile(
        r"(?:minimum of|at least|not less than|no less than)\s+(?:(" + "|".join(WORD_NUMBERS) + r")\s+)?\(?(\d+)?\)?",
        re.I)
    for m in pattern.finditer(search_text(text)):
        value = int(m.group(2)) if m.group(2) else WORD_NUMBERS.get((m.group(1) or "").lower())
        if value is not None:
            out.append({"op": ">=", "value": value, "raw": m.group(0).strip()})
    return out


_DATE = re.compile(
    r"(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s*)?"
    r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),\s*(\d{4})"
    r"(?:\s+(\d{1,2}):(\d{2})\s*(AM|PM))?", re.I)


_MONTHS = r"(January|February|March|April|May|June|July|August|September|October|November|December)"
_TIME = r"(?:\s*,?\s*(?:at\s+)?(\d{1,2}):(\d{2})\s*(AM|PM))?"
_DATE_DAY_FIRST = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MONTHS + r",?\s+(\d{4})" + _TIME, re.I)
_DATE_TIME_FIRST = re.compile(r"\b(\d{1,2}):(\d{2})\s*(AM|PM)\s*(?:on\s+)?(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+"
                              + _MONTHS + r",?\s+(\d{4})", re.I)


def _iso(month: str, day: str, year: str, hh: str | None, mm: str | None, ampm: str | None) -> str | None:
    try:
        dt = datetime.strptime(f"{month} {day} {year}", "%B %d %Y")
    except ValueError:  # e.g. "31st September" misread by OCR
        return None
    if not hh:
        return dt.strftime("%Y-%m-%d")
    hour = int(hh) % 12 + (12 if ampm.upper() == "PM" else 0)
    return dt.replace(hour=hour, minute=int(mm)).strftime("%Y-%m-%dT%H:%M")


def parse_datetimes(text: str) -> list[dict]:
    """EPADS "Tuesday, October 6, 2026 11:00 AM" and Sindh-style "16th October 2026 at 03:00 PM"
    -> [{"iso": "2026-10-06T11:00", "raw": ...}], in text order."""
    found = []
    for m in _DATE.finditer(text):
        month, day, year, hh, mm, ampm = m.groups()
        found.append((m.start(), _iso(month, day, year, hh, mm, ampm), m.group(0)))
    taken = []
    for m in _DATE_TIME_FIRST.finditer(text):   # "03:00 pm on 16th October 2026"
        hh, mm, ampm, day, month, year = m.groups()
        found.append((m.start(), _iso(month, day, year, hh, mm, ampm), m.group(0)))
        taken.append((m.start(), m.end()))
    for m in _DATE_DAY_FIRST.finditer(text):
        if any(s <= m.start() < e for s, e in taken):
            continue
        day, month, year, hh, mm, ampm = m.groups()
        found.append((m.start(), _iso(month, day, year, hh, mm, ampm), m.group(0)))
    return [{"iso": iso, "raw": raw.strip()} for _, iso, raw in sorted(found) if iso]


def parse_range(condition: str) -> dict | None:
    """Numeric range of a scoring slab condition, when it can be read with confidence.

    "Staff strength 44-47" -> {"min": 44, "max": 47}; "48 or above" -> {"min": 48, "max": None};
    "between PKR 250 million and PKR 299 million" -> {"min": 250e6, "max": 299e6};
    "Five or more ... systems" -> {"min": 5, "max": None}; "Four ... systems" -> {"min": 4, "max": 4}.
    """
    text = search_text(condition)
    money = parse_money(condition)
    if "between" in text and len(money) >= 2:
        return {"min": money[0]["value"], "max": money[1]["value"], "unit": "PKR"}
    if money and re.search(r"or (?:above|more)", text):
        return {"min": money[0]["value"], "max": None, "unit": "PKR"}
    m = re.search(r"\b(\d+)\s*-\s*(\d+)\b", text)
    if m:
        return {"min": int(m.group(1)), "max": int(m.group(2))}
    m = re.search(r"\b(\d+)\s+or\s+(?:above|more)\b", text)
    if m:
        return {"min": int(m.group(1)), "max": None}
    m = re.match(r"(" + "|".join(WORD_NUMBERS) + r")\b(\s+\w+)?\s+or more\b", text)
    if m:
        return {"min": WORD_NUMBERS[m.group(1)], "max": None}
    m = re.match(r"(" + "|".join(WORD_NUMBERS) + r")\b", text)
    if m:
        n = WORD_NUMBERS[m.group(1)]
        return {"min": n, "max": n}
    return None


def format_pkr(value: float) -> str:
    if value >= 1e6:
        return f"PKR {value / 1e6:,.2f}".rstrip("0").rstrip(".") + " million"
    return f"PKR {value:,.0f}"
