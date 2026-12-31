"""Runs Part A (plan.md §4) on one PDF and returns a JSON-ready dict.

Stages: read + classify pages (1-3) -> strip headers/footers, printed page numbers (4) -> sections, paragraphs (5)
-> profile extraction + rule-based facts and candidates (6) -> merge facts, detect conflicts, link eligibility to
evaluation criteria, validate (8-9).
"""
from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path

from . import __version__, criteria_table, forms, lot_eligibility, marks_table
from .cleaning import strip_headers_footers
from .models import Finding, SourceRef
from .normalize import search_text
from .pdf_reader import LOW_CONF, read_pdf
from .profiles import PROFILES
from .rules import extract_facts, find_candidates
from .structure import assign_sections, build_paragraphs, detect_sections, mark_boilerplate

CATEGORY_ORDER = ["ELIG_LEGAL", "ELIG_FIN", "ELIG_TECH", "ELIG_STAFF", "ELIG_CERT", "ELIG_STRUCT", "SECURITY",
                  "BID_RULES", "EVAL_METHOD", "EVAL_TECH", "EVAL_FIN", "DOC_REQ", "DATES", "TECH_COMPLIANCE",
                  "COMMERCIAL", "DISQUAL", "OTHER"]
FACT_LABELS = {
    "bid_security_amount": "Bid security amount", "bid_validity_days": "Bid validity",
    "performance_guarantee_pct": "Performance guarantee", "delay_penalty": "Late delivery penalty",
    "uptime_pct": "Uptime SLA", "as_is_report_weeks": "Study / as-is report deadline",
    "completion_max_months": "Maximum completion time", "contract_signing_days": "Contract signing period",
    "onsite_support_years": "On-site support period",
}
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
MANDATORY_CATEGORIES ={"SECURITY", "BID_RULES", "ELIG_STRUCT", "TECH_COMPLIANCE", "DOC_REQ"}
STOPWORDS = set("must have been with that this from their they shall provide bidder bidders firm evidence least "
                "years year related successfully running months document documents supporting along each".split())


def _same_source(a: SourceRef, b: SourceRef) -> bool:
    """Same page and one quote contains the other (the profile quotes a whole BDS clause, the rules one sentence)."""
    if a.pdf_page != b.pdf_page:
        return False
    x, y = (re.sub(r"^bds \d+:\s*", "", search_text(s.text)) for s in (a, b))
    return x in y or y in x


def merge_facts(facts: list[dict]) -> list[dict]:
    """One finding per fact key; several different values for the same key become a conflict."""
    by_key: dict[str, list[dict]] = {}
    for f in facts:
        by_key.setdefault(f["key"], []).append(f)
    findings = []
    for key, items in by_key.items():
        values: dict[str, dict] = {}
        for f in items:
            # dates: "2026-10-16" and "2026-10-16T15:00" are the same deadline, one just gives the time too
            group = str(f["value"])[:10] if ISO_DATE.match(str(f["value"])) else str(f["value"])
            v = values.setdefault(group, {"value": f["value"], "display": f["display"], "sources": [],
                                          "standard": True})
            if len(str(f["value"])) > len(str(v["value"])):
                v["value"], v["display"] = f["value"], f["display"]
            v["standard"] = v["standard"] and f.get("standard", False)
            if not any(_same_source(s, f["source"]) for s in v["sources"]):
                v["sources"].append(f["source"])
        # precedence (plan.md stage 9): the tender-specific value beats standard text such as the ITB
        overridden = []
        if any(not v["standard"] for v in values.values()):
            overridden = [v for v in values.values() if v["standard"]]
            values = {k: v for k, v in values.items() if not v["standard"]}
        category = items[0]["category"]
        kind = "mandatory" if category in MANDATORY_CATEGORIES else "informational"
        label = FACT_LABELS.get(key, key.replace("_", " ").capitalize())
        notes = [{"value": v["value"], "display": v["display"],
                  "pages": [s.printed_page or s.pdf_page for s in v["sources"]],
                  "why": "stated in standard text; the tender-specific value prevails"} for v in overridden]
        if len(values) == 1:
            v = next(iter(values.values()))
            low = [s for s in v["sources"] if s.ocr_conf is not None and s.ocr_conf < LOW_CONF]
            flags = [f"low OCR confidence ({min(s.ocr_conf for s in low):.2f}): check this value on page "
                     f"{', '.join(str(s.printed_page or s.pdf_page) for s in low)}"] if low and len(low) == len(
                v["sources"]) else []
            data = {"key": key, "value": v["value"], "confirmed_by_sources": len(v["sources"])}
            if notes:
                data["overridden"] = notes
            findings.append({"category": category, "kind": kind, "summary": v["display"], "data": data,
                             "sources": v["sources"], "flags": flags})
        else:
            listing = " | ".join(f"{v['display']} (p.{', '.join(str(s.printed_page or s.pdf_page) for s in v['sources'])})"
                                 for v in values.values())
            if notes:
                listing += " (standard-text values set aside: " + ", ".join(n["display"] for n in notes) + ")"
            findings.append({"category": category, "kind": kind,
                             "summary": f"CONFLICT — {label} is stated {len(values)} different ways: {listing}",
                             "data": {"key": key, "values": [{"value": v["value"], "display": v["display"],
                                                              "pages": [s.printed_page for s in v["sources"]]}
                                                             for v in values.values()]},
                             "sources": [s for v in values.values() for s in v["sources"]],
                             "flags": ["conflict: needs a human decision"]})
    return findings


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", search_text(text)) if w not in STOPWORDS}


def _numbers(data: dict) -> set[float]:
    nums = {a["value"] for a in data.get("amounts", [])}
    nums |= {float(m["value"]) for m in data.get("minimums", [])}
    return nums


def link_eligibility_to_evaluation(findings: list[dict]) -> None:
    """Marks when a knock-out criterion is also scored (plan.md §18.3 #3), so one answer can serve both."""
    elig = [f for f in findings if f["category"].startswith("ELIG_") and "number" in f["data"]
            and not f["data"].get("lot")]
    evals = [f for f in findings if f["category"] == "EVAL_TECH" and not f["data"].get("lot")]
    # a lot's eligibility list and its marks table list the same items in the same order (HEMIS): pair them by place
    for lot in dict.fromkeys(f["data"]["lot"] for f in findings if f["data"].get("lot")):
        e_lot = sorted((f for f in findings if f["category"].startswith("ELIG_") and f["data"].get("lot") == lot),
                       key=lambda f: f["data"]["number"])
        t_lot = sorted((f for f in findings if f["category"] == "EVAL_TECH" and f["data"].get("lot") == lot),
                       key=lambda f: f["data"]["number"])
        if e_lot and len(e_lot) == len(t_lot):
            for e, t in zip(e_lot, t_lot):
                e["data"]["also_scored_in"] = t["data"]["number"]
                t["data"].setdefault("also_eligibility", []).append(e["data"]["number"])
    for e in elig:
        best, best_score = None, 0.0
        for t in evals:
            a, b = _content_words(e["data"]["requirement"]), _content_words(t["data"]["criterion"])
            score = len(a & b) / max(1, len(a | b))
            if _numbers(e["data"]) & _numbers(t["data"]):
                score += 0.3
            if score > best_score:
                best, best_score = t, score
        if best is not None and best_score >= 0.25:
            e["data"]["also_scored_in"] = best["data"]["number"]
            e["data"]["link_score"] = round(best_score, 2)
            best["data"].setdefault("also_eligibility", []).append(e["data"]["number"])


def eligibility_table(pdf, pages, findings: list[dict], warnings: list[str]) -> list[dict]:
    """A numbered "# | Criterion | Requirement | Evidence" table of eligibility criteria (often in the terms of
    reference). It is used when it says it replaces the data sheet's qualification requirements, or when nothing else
    was found; the replaced items stay in the findings, marked as replaced, so the change can be checked."""
    table = criteria_table.read(pdf, pages)
    if table is None:
        return []
    heading = table["heading"]
    page = pages[heading.page - 1].printed or heading.page
    current = [f for f in findings if "requirement" in f["data"] and "number" in f["data"]
               and f["category"] != "EVAL_TECH"]
    if current and not table["replaces"]:
        warnings.append(f"A second list of eligibility criteria was found on page {page} ({heading.text}); "
                        "only the data sheet's list is used — check both")
        return []
    for f in current:
        f.update(category="OTHER", kind="informational",
                 summary=f"Replaced by the eligibility criteria on page {page}: {f['summary']}",
                 data={"replaced_by_page": page, "replaced": f["data"]})
    if current:
        warnings.append(f"The eligibility criteria on page {page} replace the data sheet's qualification "
                        f"requirements (as the RFP states); {len(current)} replaced item(s) kept in Findings")
    return criteria_table.findings(table, pages)


def run(pdf: str | Path, ocr: bool = True, progress=None) -> dict:
    """progress(stage, done, total, note) is called as work advances (OCR reports per page)."""
    report = progress or (lambda *a, **k: None)
    report("Reading PDF", 0, 1)
    meta, pages = read_pdf(pdf, ocr=ocr, progress=progress)
    report("Finding sections and requirements", 0, 1)
    cleanup = strip_headers_footers(pages)
    sections = detect_sections(pages)

    profile = next((p for p in PROFILES if p.detect(cleanup, pages)), None)
    mark_boilerplate(sections)
    assign_sections(pages, sections)
    paragraphs = build_paragraphs(pages, sections)

    findings: list[dict] = []
    facts: list[dict] = []
    warnings: list[str] = []
    parsed_sections: set[str] = set()
    if profile:
        extractor = profile.Extractor(pages, sections)
        extractor.run()
        findings += extractor.findings
        facts += extractor.facts
        warnings += extractor.warnings
        parsed_sections = {s.title for s in sections if any(k in s.title.lower() for k in profile.PARSED_SECTIONS)}
    findings += eligibility_table(pdf, pages, findings, warnings)
    if not any(f["category"] == "EVAL_TECH" for f in findings):
        findings += marks_table.findings(marks_table.read(pages), pages)
    if not any("requirement" in f["data"] for f in findings):
        lot_criteria = lot_eligibility.criteria(pdf, pages)
        findings += lot_criteria
        if lot_criteria:
            security = lot_eligibility.bid_security(pages, {f["data"]["lot"] for f in lot_criteria})
            facts += [security] if security else []
    findings += forms.findings(forms.find(pages), findings)
    facts += extract_facts(paragraphs)
    findings += merge_facts(facts)
    link_eligibility_to_evaluation(findings)

    findings.sort(key=lambda f: (CATEGORY_ORDER.index(f["category"]) if f["category"] in CATEGORY_ORDER else 99,
                                 f["data"].get("number", 0)))
    numbered = [Finding(id=f"F-{i:03d}", **f) for i, f in enumerate(findings, 1)]
    candidates = find_candidates(paragraphs, parsed_sections)
    scanned = [p.number for p in pages if p.kind == "scanned" and not p.lines]
    if scanned:
        warnings.append(f"{len(scanned)} scanned page(s) have no text"
                        f"{' (OCR was turned off)' if not ocr else ' even after OCR'}: "
                        f"{scanned[:20]}{'...' if len(scanned) > 20 else ''}")
    if meta["ocr"]["low_confidence_lines"]:
        warnings.append(f"{meta['ocr']['low_confidence_lines']} OCR line(s) read with confidence below {LOW_CONF}; "
                        "numbers from them are flagged for checking")

    return {
        "pipeline_version": __version__,
        "document": meta,
        "profile": profile.NAME if profile else "GENERIC",
        "processing": {
            **cleanup,
            "sections_found": len(sections),
            "paragraphs": len(paragraphs),
            "warnings": warnings,
        },
        "sections": [asdict(s) for s in sections],
        "findings": [f.to_dict() for f in numbered],
        "candidates": candidates,
    }