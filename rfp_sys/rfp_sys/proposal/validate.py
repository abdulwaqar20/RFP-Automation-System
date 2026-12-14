"""Validation report for the assembled proposal (written by `run <job> assemble`).

    validation/validation_report.md / .json   what to read first
    validation/vendor_confirm.csv             every [VENDOR TO CONFIRM] in the document, by subsection
    validation/kb_copy_check.json             approved SCS text: identical to the source DOCX?
Checks: approved text copied unchanged, structure order, requirement coverage (ledger), unconfirmed
vendor information, SCS paragraphs skipped / held back, internal ids leaking into the DOCX,
delivery-model wording, client name in fixed text.
"""
from __future__ import annotations

import csv
import json
import re
from collections import Counter

import docx
from docx.oxml.ns import qn

PH = re.compile(r"\[VENDOR TO CONFIRM[^\]]*\]")


def _doc_walk(path):
    """[(current heading, text)] for every paragraph and table cell of the DOCX."""
    d = docx.Document(str(path))
    out, cur, heads = [], "(front matter)", []
    for el in d.element.body.iterchildren():
        if el.tag == qn("w:p"):
            p = docx.text.paragraph.Paragraph(el, d)
            if p.style is not None and p.style.name in ("Heading 1", "Heading 2"):
                cur = p.text.strip()
                heads.append(cur)
            elif p.text.strip():
                out.append((cur, p.text.strip()))
        elif el.tag == qn("w:tbl"):
            for t in el.iter(qn("w:t")):
                pass
            for tc in el.iter(qn("w:tc")):
                txt = " ".join("".join(t.text or "" for t in p.iter(qn("w:t"))) for p in tc.iter(qn("w:p"))).strip()
                if txt:
                    out.append((cur, txt))
    return out, heads


def write_report(project, res: dict, chk: list[dict], files: dict, reqs: dict, structure: dict,
                 corpus: str, docx_path) -> dict:
    out = project.path("validation")
    out.mkdir(parents=True, exist_ok=True)
    walk, heads = _doc_walk(docx_path)
    text = "\n".join(t for _, t in walk)
    problems, warnings = [], []

    bad = [r for r in chk if r["status"] != "ok"]
    (out / "kb_copy_check.json").write_text(json.dumps(
        {"segments": len(chk), "identical": len(chk) - len(bad), "problems": bad,
         "warnings": res["warnings"]}, indent=1, ensure_ascii=False), encoding="utf-8")
    for r in bad:
        problems.append(f"approved SCS text modified/missing: {r['id']} ({r['unit']}): "
                        f"{r['status']} {'; '.join(r.get('problems', []))}")
    warnings += res["warnings"]

    expected = []
    for s in structure["sections"]:
        expected.append(f"{s['id']}. {s['title']}")
        expected += [f"{x['id']} {x['title']}" for x in s["subsections"]]
    if heads != expected:
        problems.append("headings differ from proposal_structure.json (order / wording)")

    ledger_p = project.path("proposal", "ledger.json")
    coverage = {}
    if ledger_p.exists():
        rows = json.loads(ledger_p.read_text(encoding="utf-8"))
        coverage = dict(Counter(r["coverage_status"] for r in rows))
        gaps = [r for r in rows if r["coverage_status"] == "fixed_section_gap"]
        if gaps:
            by = Counter(r["subsection"].split(" ")[0] for r in gaps)
            warnings.append(f"{len(gaps)} requirement(s) sit in fixed sections (no text generated) and are only partly "
                            f"or not answered by the approved text: " + ", ".join(f"{k} ({n})" for k, n in sorted(by.items()))
                            + ". Listed in proposal/ledger.csv as fixed_section_gap")
        for st in ("pending", "not_addressed", "unplaced"):
            ids = [r["requirement_id"] for r in rows if r["coverage_status"] == st]
            if ids:
                (problems if st != "unplaced" else warnings).append(
                    f"{len(ids)} requirement(s) {st}: {', '.join(ids[:15])}{' ...' if len(ids) > 15 else ''}")
    else:
        warnings.append("no proposal/ledger.json: run 'run <job> generate' first")

    ph_rows = [(h, m) for h, t in walk for m in PH.findall(t)]
    with (out / "vendor_confirm.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["subsection", "placeholder", "your_answer"])
        for h, m in ph_rows:
            w.writerow([h, m, ""])

    leaks = sorted(set(re.findall(r"\bREQ-\d{3}\b|\bc\d{5}\b", text)))
    if leaks:
        problems.append("internal ids visible in the DOCX: " + ", ".join(leaks[:10]))
    if re.search(r"Software as a Service", text) and re.search(r"Solution as a Service", corpus, re.I):
        warnings.append("wording: the DOCX says 'Software as a Service' but the RFP says 'Solution as a Service'")
    if corpus:
        for term in structure.get("client_short", "").split():
            if term and term in text and term not in corpus:
                warnings.append(f"client name '{term}' appears in the proposal but not in the RFP")
    if res["empty"]:
        warnings.append("subsections with no content (placeholder printed): " + ", ".join(res["empty"]))

    held = [s for s in res["skipped"] if s["why"].startswith("held back")]
    report = {
        "approved_text": {"segments_placed": len(chk), "identical": len(chk) - len(bad)},
        "requirement_coverage": coverage,
        "vendor_confirm_placeholders": len(ph_rows),
        "vendor_confirm_by_subsection": dict(Counter(h.split(" ")[0] for h, _ in ph_rows)),
        "held_back_scs_text": [{"id": s["id"], "subsection": s["target"], "text": s["preview"], "why": s["note"]}
                               for s in held],
        "skipped_conditional": [{"id": s["id"], "subsection": s["target"], "text": s["preview"], "why": s["why"]}
                                for s in res["skipped"] if s not in held],
        "table_rows_skipped": [r for p in res["placed"] for r in p.get("rows_skipped", [])],
        "toc_pages_filled": res.get("toc_pages_filled", 0),
        "problems": problems, "warnings": warnings}
    (out / "validation_report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    L = ["# Validation report", "",
         f"- approved SCS text: {report['approved_text']['identical']}/{len(chk)} segments identical to source",
         f"- requirement coverage: {coverage or 'n/a'}",
         f"- [VENDOR TO CONFIRM] in the document: {len(ph_rows)} (see vendor_confirm.csv)", ""]
    L += ["## Problems"] + ([f"- {p}" for p in problems] or ["- none"]) + ["", "## Warnings"] + \
         ([f"- {w}" for w in warnings] or ["- none"]) + ["", "## SCS paragraphs held back until you confirm"]
    L += [f"- {s['id']} -> {s['subsection']}: {s['text'][:70]} | {s['why']}" for s in report["held_back_scs_text"]] or ["- none"]
    L += ["", "## SCS paragraphs skipped (the RFP does not mention their topic)"]
    L += [f"- {s['id']} -> {s['subsection']}: {s['text'][:70]}" for s in report["skipped_conditional"]] or ["- none"]
    if report["table_rows_skipped"]:
        L += ["", "## Security-checklist rows left out"] + [f"- {r['row'][:50]}: {r['why'][:60]}" for r in report["table_rows_skipped"]]
    (out / "validation_report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return report