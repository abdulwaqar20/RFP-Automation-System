"""Readable Markdown report of a pipeline result (plan.md Stage 16, extraction part only — no answers yet)."""
from __future__ import annotations

from .normalize import format_pkr


def _page(src: dict) -> str:
    return f"p.{src['printed_page']}" if src.get("printed_page") else f"PDF p.{src['pdf_page']}"


def _pages(f: dict) -> str:
    seen = []
    for s in f["sources"]:
        p = _page(s)
        if p not in seen:
            seen.append(p)
    return ", ".join(seen)


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _by(result: dict, *categories: str) -> list[dict]:
    return [f for f in result["findings"] if f["category"] in categories]


def render(result: dict) -> str:
    doc, findings = result["document"], result["findings"]
    facts = {f["data"].get("key"): f for f in findings if "key" in f["data"]}
    subject = facts.get("subject", {}).get("summary", doc["file"])
    ref = facts.get("contract_id", {}).get("data", {}).get("value", "")
    out = [f"# {subject}", ""]
    if ref:
        out.append(f"**Tender reference:** {ref}  ")
    if "procuring_agency" in facts:
        out.append(f"**Procuring agency:** {facts['procuring_agency']['summary']}  ")
    out += [f"**Source file:** {doc['file']} ({doc['page_count']} pages, profile `{result['profile']}`)  ",
            "*Generated automatically — every item cites the RFP page. The official RFP is the binding document.*",
            ""]

    conflicts = [f for f in findings if any(fl.startswith("conflict") for fl in f["flags"])]
    flagged = [f for f in findings if f["flags"] and f not in conflicts]
    if conflicts or flagged:
        out += ["## ⚠ Needs a human decision", ""]
        for f in conflicts:
            out.append(f"- **{f['summary']}**")
        for f in flagged:
            out.append(f"- {f['id']} {f['summary'][:90]} — {'; '.join(f['flags'])} ({_pages(f)})")
        out.append("")

    out += ["## Key dates", "", "| What | When | Page |", "|---|---|---|"]
    for f in _by(result, "DATES"):
        what, _, when = f["summary"].partition(": ")
        out.append(f"| {_cell(what if when else f['summary'])} | {_cell(when)} | {_pages(f)} |")
    out.append("")

    out += ["## Bid rules and securities", "", "| Rule | Page |", "|---|---|"]
    for f in _by(result, "ELIG_STRUCT", "BID_RULES", "SECURITY"):
        if "number" in f["data"] or f in conflicts:
            continue
        out.append(f"| {_cell(f['summary'])} | {_pages(f)} |")
    out.append("")

    elig = [f for f in findings if f["category"].startswith("ELIG_") and "number" in f["data"]
            or (f["category"] == "SECURITY" and "number" in f["data"])]
    elig.sort(key=lambda f: f["data"]["number"])
    out += ["## Eligibility criteria (knock-out)", "",
            "| # | Requirement | Proof needed | Also scored | Page |", "|---|---|---|---|---|"]
    for f in elig:
        d = f["data"]
        scored = f"criterion {d['also_scored_in']}" if d.get("also_scored_in") else ""
        proof = {True: "Yes", False: "No", None: "?"}[d.get("document_required")]
        out.append(f"| {d['number']} | {_cell(d['requirement'])} | {proof} | {scored} | {_pages(f)} |")
    types = next((f for f in findings if f["summary"] == "Allowed bidder types and registrations"), None)
    if types:
        out += ["", f"Allowed bidder types: {', '.join(types['data']['bidder_types'])}.  ",
                f"Registrations listed: {', '.join(types['data']['registrations'])}."]
    out.append("")

    method = next((f for f in _by(result, "EVAL_METHOD") if "technical_marks" in f["data"]), None)
    out += ["## Technical evaluation", ""]
    if method:
        d = method["data"]
        ok = all(d["checks"].values())
        out += [f"**{method['summary']}** ({_pages(method)})  ",
                f"Criteria add up to {d['criteria_marks_total']:g} of {d['technical_marks']:g} marks — "
                f"{'✓ consistent' if ok else '⚠ check failed: ' + ', '.join(k for k, v in d['checks'].items() if not v)}",
                ""]
    out += ["| # | Criterion | Max | How it is scored | Page |", "|---|---|---|---|---|"]
    for f in _by(result, "EVAL_TECH"):
        d = f["data"]
        if d["slabs"]:
            how = "<br>".join(f"{_cell(s['condition'])} → **{s['points']:g}**" for s in d["slabs"])
        else:
            how = f"{d['scored_by']} ({d['assessment'] or 'n/a'})"
        link = f" *(also eligibility #{', '.join(map(str, d['also_eligibility']))})*" if d.get("also_eligibility") else ""
        max_marks = f"{d['max_marks']:g}" if d["max_marks"] is not None else "?"
        out.append(f"| {d['number']} | {_cell(d['criterion'])}{link} | {max_marks} | {how} | {_pages(f)} |")
    out.append("")

    others = _by(result, "TECH_COMPLIANCE", "COMMERCIAL")
    if others:
        out += ["## Other key terms", "", "| Term | Page |", "|---|---|"]
        out += [f"| {_cell(f['summary'])} | {_pages(f)} |" for f in others]
        out.append("")

    docs = _by(result, "DOC_REQ")
    if docs:
        out += ["## Documents to submit", ""]
        group = None
        for f in docs:
            if f["data"].get("group") != group:
                group = f["data"].get("group")
                out += ["", f"**{group}**"]
            out.append(f"- [ ] {f['summary']} ({_pages(f)})")
        out.append("")

    scope = next((f for f in _by(result, "OTHER") if "positions" in f["data"]), None)
    if scope:
        out += ["## Scope", ""]
        out += [f"{p['number']}. {p['title']}" for p in scope["data"]["positions"]]
        out.append("")

    cands = result["candidates"]
    disq = [c for c in cands if c["disqualification"] and not c["boilerplate"]]
    out += ["## Rejection / disqualification clauses outside the standard text", ""]
    out += [f"- {_cell(c['text'][:300])} (p.{c['printed_page'] or c['pdf_page']}, {c['section']})" for c in disq] or ["- none"]
    out.append("")

    p = result["processing"]
    kinds = doc["page_kinds"]
    out += ["## Processing notes", "",
            f"- Pages: {kinds['digital']} digital, {kinds['mixed']} mixed, {kinds['scanned']} scanned; "
            f"PDF bookmarks: {'yes' if doc['has_bookmarks'] else 'no'}",
            f"- Printed page = PDF page − {p['printed_page_offset']}" if p["printed_page_offset"] is not None
            else "- No printed page numbers found",
            (f"- OCR: {doc['ocr']['pages_read']} page(s) read, {doc['ocr']['lines']} lines, mean confidence "
             f"{doc['ocr']['mean_confidence']}, {doc['ocr']['low_confidence_lines']} low-confidence line(s); "
             "quotes from scanned pages are OCR readings — check numbers against the PDF")
            if doc.get("ocr", {}).get("lines") else "- OCR: not needed",
            f"- Sections found: {p['sections_found']}; paragraphs: {p['paragraphs']}; findings: {len(findings)}; "
            f"other requirement-like paragraphs for review: {len(cands)} "
            f"({sum(1 for c in cands if not c['boilerplate'])} outside standard text)",
            f"- Removed repeating header/footer: {', '.join(p['header_footer_patterns']) or 'none'}"]
    out += [f"- ⚠ {w}" for w in p["warnings"]]
    out.append("")
    return "\n".join(out)
