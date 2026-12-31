"""Phase 6b - technical response generation (RFP-only mode).

Flow
  1. plan      group the extracted requirements into proposal sections (editable file
               sections/plan.json; edit it, then generate - it is never overwritten
               unless you ask for --replan)
  2. evidence  for every batch of requirements: the RFP text they came from + hybrid
               retrieval hits (+ approved KB passages once a KB exists)
  3. write     Qwen3 writes one technical approach per requirement
  4. guard     code removes company-specific claims, flags numbers that are not in the
               evidence, makes sure every requirement has an answer
  5. outputs   sections/<id>.json, sections/compliance.json, sections/preview.md,
               sections/vendor_inputs.csv, sections/generation_report.json

Company facts are never invented: anything about the Vendor itself becomes
[VENDOR TO CONFIRM: ...] and is listed in vendor_inputs.csv for you to fill in.
Eligibility / evaluation items (turnover, staff, experience, certificates ...) go to a
compliance matrix with [VENDOR TO CONFIRM] answers instead of generated prose.
"""
from __future__ import annotations

import csv
import json
import re
import time
from collections import Counter

from rfp_sys.core import llm
from rfp_sys.config import SETTINGS
from rfp_sys.pipeline.sources import build_evidence, open_sources

PH = "[VENDOR TO CONFIRM"
TECH_CATEGORIES = {"functional", "technical", "security", "integration", "performance_sla",
                   "support_maintenance", "training", "data_migration", "compliance_legal"}
COMPLIANCE_CATEGORIES = {"eligibility_qualification", "evaluation_criteria"}
BATCH_MAX_REQS = 8
BATCH_MAX_CHARS = 3200

BATCH_SCHEMA = {
    "type": "object",
    "properties": {"responses": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "requirement_id": {"type": "string"},
            "approach": {"type": "string"},
            "vendor_inputs": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["requirement_id", "approach", "vendor_inputs"],
    }}},
    "required": ["responses"],
}
OVERVIEW_SCHEMA = {"type": "object", "properties": {"overview": {"type": "string"}},
                   "required": ["overview"]}

SYSTEM = ("You are a senior solution architect writing the technical response of a vendor's "
          "proposal to a tender (RFP). You write precise, implementation-level text in a "
          "professional third-person voice (\"the proposed solution\", \"the Vendor\"). "
          "You answer with JSON only.")

BATCH_PROMPT = """Proposal section: {title}

Requirements to answer:
{requirements}

RFP excerpts (the tender's own text; use them for scope, terminology and numbers):
{rfp}

RFP deployment and hosting constraints (apply to every answer; never propose anything that \
contradicts them, for example public-cloud hosting or data leaving the stated location):
{context}

Approved knowledge-base excerpts about the Vendor (the ONLY allowed source of company facts):
{kb}

For EACH requirement write a technical response.

How to write it:
- 3 to 6 sentences. Describe HOW the proposed solution meets the requirement: components, \
data flow, configuration, controls, standards, integration points. Be specific to the \
requirement's wording; do not just repeat it. Vary how sentences and responses begin.
- Mention testing or acceptance only when the requirement can actually be verified by a test \
(for example failover, backup restore, access control, performance); do not end every \
response with a testing sentence.
- Do not design beyond the requirement: do not add mandatory features (such as biometrics) \
that the requirement does not ask for.
- If the requirement mentions a policy, target, threshold, frequency, capacity or period \
without giving its value (for example a retention policy, RTO/RPO, response time, backup \
frequency, number of concurrent users), you MUST write [VENDOR TO CONFIRM: proposed <that \
parameter>] for that value. Never write "aligned with the RFP requirements" or similar to \
hide a missing value.
- Use generic, industry-standard approaches and open standards / protocols (for example REST \
APIs, LDAP, TLS, role-based access control, multi-factor authentication, CSV/JSON export). \
Do not name commercial products, brands or cloud vendors.
- Numbers, dates, durations, percentages and names may only come from the requirement or the \
RFP excerpts. If a value is needed but the RFP does not give it (uptime target, RTO/RPO, \
response time, number of users, ...), write [VENDOR TO CONFIRM: proposed <parameter>].
- Never state or imply anything about the Vendor itself: its experience, past projects, \
clients, certifications, team members or headcount, product or platform names, partnerships, \
years in business, awards or existing deployments. If a requirement asks for such a fact, \
write [VENDOR TO CONFIRM: <what must be provided>]. Company facts may be used only if they \
appear in the knowledge-base excerpts above.
- Do not use "we" or "our".
- In "vendor_inputs" list, as short phrases, what the Vendor must supply for this requirement \
(empty list if nothing).

Return {{"responses": [{{"requirement_id": "...", "approach": "...", "vendor_inputs": []}}]}} \
with exactly one entry per requirement, using the requirement IDs given."""

OVERVIEW_PROMPT = """Proposal section: {title}

RFP excerpts:
{rfp}

Write a 3 to 5 sentence overview of how the proposed solution approaches the scope of this \
section, based only on the RFP excerpts. Same rules as for requirement responses: generic \
industry-standard approach, no commercial product names, nothing about the Vendor's own \
experience or capabilities, no invented numbers. Return {{"overview": "..."}}."""


# ======================================================================= plan
def _load_requirements(project) -> dict:
    data = json.loads(project.path("requirements", "requirements.json").read_text(encoding="utf-8"))
    return {r["id"]: r for r in data["requirements"]}


def _is_scoring_band(text: str) -> bool:
    """'... for at least 6 months (5)': a marks band of the evaluation table, not a requirement."""
    return len(text) < 240 and bool(re.search(r"\(\s*\d{1,2}\s*\)\s*\.?\s*$", text.strip()))


NUMBERED_HEADING_RE = re.compile(r"^\d+[.)]\s+[A-Za-z][A-Za-z/ ,&-]{2,60}$")
ACK_RE = re.compile(
    r"\b(?:Procuring Agency|PBG|Performance Bank Guarantee|bid security|bid validity|"
    r"reserves the right|shall be disqualified|will not be permitted|not be entertained|"
    r"selection technique|valid for a period|remain valid)\b", re.I)


def non_requirement_reason(text: str) -> str | None:
    """Table headings, list headings and footnotes that were extracted as 'requirements'."""
    t = _bare(text)
    if t.startswith("*"):
        return "footnote"
    if NUMBERED_HEADING_RE.match(t) or "list of documents required" in t.lower():
        return "list heading"
    return None


def compliance_kind(text: str) -> str:
    """'evidence' = the Vendor must supply something; 'acknowledge' = bid terms written
    about the Procuring Agency / bid security / guarantees that the Vendor accepts."""
    return "acknowledge" if ACK_RE.search(text) else "evidence"


def _strip_number(t: str) -> str:
    return re.sub(r"^\s*(?:\d+(?:\.\d+)*[.)]?\s*|[A-Z]\.\s+)", "", t).strip() or t


BIG_SECTION = 40          # sections with more requirements are split by sub-section
MIN_SECTION = 3           # smaller sections are merged into "Additional Technical Requirements"


def _bare(text: str) -> str:
    return re.sub(r"^[\s•▪●◦○\-–]+", "", text).strip()


def build_plan(reqs: dict) -> dict:
    groups: dict[tuple, list[str]] = {}
    compliance, excluded = [], []
    for rid, r in reqs.items():                           # ids are in document order
        cat, pri, text = r["category"], r["priority"], r["text"]
        path = r["sources"][0]["section_path"]
        if pri == "informational":
            excluded.append({"id": rid, "reason": "informational"})
        elif cat in COMPLIANCE_CATEGORIES:
            if _is_scoring_band(text):
                excluded.append({"id": rid, "reason": "scoring band"})
            elif (why := non_requirement_reason(text)):
                excluded.append({"id": rid, "reason": why})
            else:
                compliance.append(rid)
        elif cat in TECH_CATEGORIES:
            if len(_bare(text)) < 40 and "Bid Data Sheet" in path[:1]:
                compliance.append(rid)                    # short checklist item ("Technical proposal")
                continue
            key = tuple(path[:2]) if len(path) >= 2 else tuple(path[:1]) or ("General",)
            groups.setdefault(key, []).append(rid)
        else:
            excluded.append({"id": rid, "reason": f"category: {cat}"})

    # split very large sections by their next heading level (e.g. 1.3 / 1.4 / 1.5 ...)
    final: dict[tuple, list[str]] = {}
    for key, ids in groups.items():
        if len(ids) > BIG_SECTION:
            for rid in ids:
                path = reqs[rid]["sources"][0]["section_path"]
                final.setdefault(tuple(path[:3]) if len(path) >= 3 else key, []).append(rid)
        else:
            final[key] = ids
    # merge tiny sections
    misc: list[str] = []
    big = {}
    for key, ids in final.items():
        (misc.extend(ids) if len(ids) < MIN_SECTION else big.__setitem__(key, ids))
    sections = [{"title": _strip_number(key[-1]), "source_path": list(key), "requirements": ids}
                for key, ids in big.items()]
    if misc:
        sections.append({"title": "Additional Technical Requirements", "source_path": [],
                         "requirements": sorted(misc)})
    out = [{"id": f"s{n:02d}", **sec} for n, sec in enumerate(sections, start=1)]
    return {"version": 1, "sections": out, "compliance": sorted(compliance), "excluded": excluded}


def make_plan(project, replan: bool = False) -> dict:
    path = project.path("sections", "plan.json")
    if path.exists() and not replan:
        return json.loads(path.read_text(encoding="utf-8"))
    plan = build_plan(_load_requirements(project))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, indent=1, ensure_ascii=False), encoding="utf-8")
    return plan


def _batches(reqs: list[dict]) -> list[list[dict]]:
    out, cur, chars = [], [], 0
    for r in reqs:
        n = min(len(r["text"]), 600)
        if cur and (len(cur) >= BATCH_MAX_REQS or chars + n > BATCH_MAX_CHARS):
            out.append(cur)
            cur, chars = [], 0
        cur.append(r)
        chars += n
    if cur:
        out.append(cur)
    return out


def print_plan(project, replan: bool = False) -> None:
    plan = make_plan(project, replan)
    reqs = _load_requirements(project)
    calls = 0
    print(f"Plan file: {project.path('sections', 'plan.json')}  (edit it, then run generate)\n")
    for s in plan["sections"]:
        nb = len(_batches([reqs[i] for i in s["requirements"] if i in reqs]))
        calls += nb + 1
        print(f"  {s['id']}  {len(s['requirements']):>3} requirements, {nb} batches  {s['title'][:70]}")
    print(f"\nCompliance matrix (no LLM): {len(plan['compliance'])} items")
    reasons = Counter(e["reason"] for e in plan["excluded"])
    print("Excluded: " + ", ".join(f"{n} {r}" for r, n in reasons.items()))
    print(f"LLM calls: {calls}  (about {calls * 45 // 60}-{calls * 75 // 60} min on a Colab T4)")


# ================================================================== generation
def _fmt_reqs(batch: list[dict]) -> str:
    return "\n".join(f"- {r['id']} [{r['priority']}]: {r['text'][:600]}" for r in batch)


def _fmt_evidence(evidence: list[dict], kind: str) -> str:
    items = [e for e in evidence if e["kind"] == kind]
    if not items:
        return "(none provided)" if kind == "kb" else "(none)"
    return "\n\n".join(f"[{e['id']}] ({e['label']})\n{e['text']}" for e in items)


# ---- guards ---------------------------------------------------------------
CLAIM_PATTERNS = [re.compile(p, re.I) for p in [
    r"\b(?:we|our|ours)\b",
    r"\byears? of (?:proven )?experience\b",
    r"\bproven (?:track record|experience|expertise)\b",
    r"\btrack record\b",
    r"\b(?:iso|iec)[\s/-]?\d{3,5}\b",
    r"\bcertified\b",
    r"\bcertifications?\b",
    r"\bpreviously (?:delivered|implemented|deployed)\b",
    r"\bsuccessfully (?:delivered|implemented|deployed)\b",
    r"\b(?:existing|current) (?:clients|customers|deployments)\b",
    r"\b(?:industry|market)[- ]leading\b|\baward[- ]winning\b|\bworld[- ]class\b",
    r"\b(?:the vendor's|the company's) (?:team|engineers|experts|platform|product|experience|portfolio)\b",
    r"\b(?:dedicated|experienced|skilled|qualified|certified|trained) (?:\w+ ){0,2}(?:team|engineers|staff|experts|professionals|resources)\b",
    r"\bstaffed with\b",
    r"\bteam of \w+",
]]

# Values the requirement mentions but does not define: the Vendor must propose them, so the
# writer may not hide them behind "the required duration" / "regular intervals".
PARAM_RULES = [
    (r"\bretention\b", "data retention period", "retention"),
    (r"\bbackups?\b", "backup frequency", "backup"),
    (r"\bRTO\b|recovery time objective", "RTO", "rto"),
    (r"\bRPO\b|recovery point objective", "RPO", "rpo"),
    (r"\buptime\b", "uptime target", "uptime"),
    (r"\bresponse[- ]time\b", "response time target", "response"),
    (r"\blatency\b", "latency target", "latency"),
    (r"\bthroughput\b", "throughput target", "throughput"),
    (r"\bconcurrent users?\b|\badequate number of users\b", "number of concurrent users", "concurrent"),
]


def _value_given(rx: str, text: str) -> bool:
    """Does the text give a number right next to this term (e.g. 'uptime ... 99.5%')?"""
    return any(re.search(r"\d", text[max(m.start() - 40, 0): m.end() + 80])
               for m in re.finditer(rx, text, re.I))


def add_parameter_placeholders(approach: str, req_text: str, evidence_text: str) -> tuple[str, list[str]]:
    if re.search(r"\d", req_text):
        return approach, []
    have = " ".join(PH_RE.findall(approach)).lower()
    added = []
    for rx, label, key in PARAM_RULES:
        if re.search(rx, req_text, re.I) and key not in have and not _value_given(rx, evidence_text):
            added.append(label)
    if added:
        approach = approach.rstrip() + " " + " ".join(f"[VENDOR TO CONFIRM: proposed {a}]" for a in added)
    return approach, added
VAGUE_RE = re.compile(
    r"\b(?:aligned with|as per|as specified in|as required by|in accordance with|compliant with)"
    r"\s+(?:the\s+)?(?:RFP|tender|bidding document)(?:'s)?(?:\s+requirements?)?", re.I)
PH_RE = re.compile(r"\[VENDOR TO CONFIRM:?\s*([^\]]*)\]")
REMOVED_MARK = "company-specific details (experience, references, certifications, team) to be provided by the Vendor"
NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
SENT_RE = re.compile(r"(?<=[.!?])\s+")


def normalize_placeholders(text: str) -> str:
    return re.sub(r"\[\s*vendor\s+to\s+confirm", "[VENDOR TO CONFIRM", text, flags=re.I)


def remove_company_claims(text: str, allowed_text: str) -> tuple[str, list[str]]:
    """Replace sentences that talk about the Vendor itself (unless the wording is in the
    evidence, e.g. the RFP itself says 'ISO 27001')."""
    allowed, flags, out = allowed_text.lower(), [], []
    for s in SENT_RE.split(text.strip()):
        if PH in s:
            out.append(s)
            continue
        hit = next((m.group(0) for p in CLAIM_PATTERNS
                    if (m := p.search(s)) and not re.search(
                        r"(?<![a-z0-9])" + re.escape(m.group(0).lower()) + r"(?![a-z0-9])", allowed)), None)
        if hit:
            flags.append(f"claim_removed: {hit}")
            if not any(REMOVED_MARK in o for o in out):      # one marker is enough
                out.append(f"[VENDOR TO CONFIRM: {REMOVED_MARK}]")
        else:
            out.append(s)
    return " ".join(out), flags


# Numbers that belong to a well-known standard, protocol or key size are not invented metrics.
# Only the number together with its standard is exempt ("ISO 27001", "TLS 1.2", "AES-256", "24x7"):
# a bare "100" or "365" is still checked against the RFP.
STANDARD_NUM_RE = re.compile(
    r"\b(?:ISO|IEC)(?:\s*/\s*IEC)?[\s-]*\d{4,5}(?:[:\-]\d{1,4})?"
    r"|\b(?:TLS|SSL)\s*v?\d(?:\.\d)?"
    r"|\b(?:AES|RSA|ECC|SHA|DES|3DES)[- ]?\d{1,4}\b"
    r"|\b(?:128|192|256|384|512|1024|2048|3072|4096)[- ]?bits?\b"
    r"|\bHTTPS?(?:\s*/\s*|\s+)?\d(?:\.\d)?\b|\bHTTPS?\s+\d{3}\b"
    r"|\b24\s*[x×/]\s*7(?:\s*[x×/]\s*365)?"
    r"|\b(?:port|ports)\s+\d{2,5}\b"
    r"|\b(?:OAuth|SAML|OpenID|OpenAPI|SOAP|HTML|IPv|TCP/IP|SNMP|WCAG|PCI[- ]DSS|NIST(?: SP)?)\s*v?\d+(?:\.\d+)*\b",
    re.I)


def unsupported_numbers(text: str, allowed_text: str) -> list[str]:
    visible = STANDARD_NUM_RE.sub(" ", PH_RE.sub("", text))
    allowed = {n.replace(",", "") for n in NUM_RE.findall(allowed_text)}
    bad = []
    for n in NUM_RE.findall(visible):
        clean = n.replace(",", "")
        if clean in allowed or (clean.isdigit() and int(clean) <= 3):
            continue
        bad.append(n)
    return sorted(set(bad))


def guard_response(item: dict, req: dict, evidence: list[dict], title: str) -> dict:
    allowed = " ".join([req["text"], title] + [e["text"] for e in evidence])
    text = normalize_placeholders((item.get("approach") or "").strip())
    text, flags = remove_company_claims(text, allowed)
    nums = unsupported_numbers(text, allowed)
    if nums:
        flags.append("unsupported_number: " + ", ".join(nums))
    if VAGUE_RE.search(text):
        flags.append("vague_rfp_reference")               # may be hiding a value the Vendor must set
    text, added = add_parameter_placeholders(text, req["text"], " ".join(e["text"] for e in evidence))
    if added:
        flags.append("parameter_placeholder_added: " + ", ".join(added))
    if (re.search(r"\bcloud\b", text, re.I) and "cloud" not in allowed.lower()
            and re.search(r"data[- ]?cent|on-?prem|sovereignty", allowed, re.I)):
        flags.append("hosting_conflict: mentions cloud, RFP requires deployment in the client's data centres")
    if len(text) < 40:
        flags.append("too_short")
    inputs = [x.strip() for x in item.get("vendor_inputs", []) if x.strip()]
    for found in PH_RE.findall(text):
        if found.strip() and found.strip() not in inputs:
            inputs.append(found.strip())
    return {"requirement_id": req["id"], "approach": text, "vendor_inputs": inputs, "flags": flags}


def _placeholder_response(req: dict, why: str) -> dict:
    return {"requirement_id": req["id"],
            "approach": f"[VENDOR TO CONFIRM: response not generated ({why})]",
            "vendor_inputs": [], "flags": ["not_generated"]}


# ---- LLM calls --------------------------------------------------------------
CONTEXT_QUERY = ("deployment hosting data centre on-premises cloud data residency location of data "
                 "primary and disaster recovery site infrastructure")


HOSTING_RE = (r"data[- ]?cent(?:er|re)s?|on-?prem|disaster[- ]recovery (?:site|\(DR\) site)|"
              r"within pakistan|data sovereignty|\bhosted\b|\bhosting\b|\bcloud\b|"
              r"solution as a service|\bSaaS\b")


def deployment_context(sources) -> list[dict]:
    """RFP sentences about where/how the system is hosted. Found by exact scan first (so none
    is missed), then by retrieval. Shown in every prompt so answers cannot contradict them
    (e.g. 'cloud-native' when the RFP requires deployment in the client's data centres)."""
    rfp = next((s for s in sources if s.kind == "rfp"), None)
    if not rfp:
        return []
    found = rfp.scan(HOSTING_RE, 8)
    if len(found) < 2:
        found += rfp.retrieve(CONTEXT_QUERY, 3)
    return found


def _fmt_context(items: list[dict], max_chars: int = 2200) -> str:
    out, used = [], 0
    for e in items:
        piece = f"({e['label']}) {e['text'][:900]}"
        if used + len(piece) > max_chars and out:
            break
        out.append(piece)
        used += len(piece)
    return "\n\n".join(out)


def _write_batch(title: str, batch: list[dict], evidence: list[dict],
                 context: str = "") -> dict[str, dict]:
    prompt = BATCH_PROMPT.format(title=title, requirements=_fmt_reqs(batch),
                                 rfp=_fmt_evidence(evidence, "rfp"),
                                 context=context or "(none found)",
                                 kb=_fmt_evidence(evidence, "kb"))
    data = llm.chat_json([{"role": "system", "content": SYSTEM},
                          {"role": "user", "content": prompt}], BATCH_SCHEMA, num_predict=3000)
    return {x.get("requirement_id"): x for x in data.get("responses", [])}


def _write_overview(title: str, evidence: list[dict]) -> str:
    prompt = OVERVIEW_PROMPT.format(title=title, rfp=_fmt_evidence(evidence, "rfp"))
    data = llm.chat_json([{"role": "system", "content": SYSTEM},
                          {"role": "user", "content": prompt}], OVERVIEW_SCHEMA, num_predict=800)
    text, _ = remove_company_claims(normalize_placeholders(data.get("overview", "").strip()),
                                    " ".join(e["text"] for e in evidence))
    return text


def generate(project, limit: int | None = None, sections: list[str] | None = None) -> list[str]:
    reqs = _load_requirements(project)
    plan = make_plan(project)
    raw = project.path("sections", "raw")
    raw.mkdir(parents=True, exist_ok=True)
    sources = open_sources(project)
    failed, done, t_start = [], 0, time.time()
    ctx_items = deployment_context(sources)
    ctx_text = _fmt_context(ctx_items)
    try:
        for sec in plan["sections"]:
            if sections and not any(s.lower() in sec["title"].lower() for s in sections):
                continue
            batches = _batches([reqs[i] for i in sec["requirements"] if i in reqs])
            for k, batch in enumerate(batches, start=1):
                path = raw / f"{sec['id']}-b{k:02d}.json"
                if path.exists():
                    continue                                   # resume
                if limit and done >= limit:
                    break
                t0 = time.time()
                try:
                    evidence = build_evidence(sources, sec["title"], batch)
                    got = _write_batch(sec["title"], batch, evidence, ctx_text)
                    missing = [r for r in batch if r["id"] not in got]
                    if missing:                                # one retry for what was skipped
                        got.update(_write_batch(sec["title"], missing, evidence, ctx_text))
                    responses = [guard_response(got[r["id"]], r, evidence + ctx_items, sec["title"])
                                 if r["id"] in got else _placeholder_response(r, "model skipped it")
                                 for r in batch]
                    ov_path = raw / f"{sec['id']}-overview.json"
                    if not ov_path.exists():
                        ov_path.write_text(json.dumps(
                            {"overview": _write_overview(sec["title"], evidence)},
                            ensure_ascii=False), encoding="utf-8")
                except Exception as e:
                    failed.append({"section": sec["id"], "batch": k, "error": str(e)[:200]})
                    print(f"[{sec['id']} b{k}] FAILED: {str(e)[:100]}")
                    if isinstance(e, llm.LLMError) and "unreachable" in str(e):
                        raise RuntimeError(str(e)) from e      # tunnel down: stop now
                    continue
                path.write_text(json.dumps({
                    "section_id": sec["id"], "batch": k, "responses": responses,
                    "evidence": [{k2: e[k2] for k2 in ("id", "kind", "chunk_id", "label")}
                                 for e in evidence]}, ensure_ascii=False, indent=1),
                    encoding="utf-8")
                done += 1
                print(f"[{sec['id']} b{k}/{len(batches)}] {len(batch)} requirements "
                      f"({time.time() - t0:.0f}s)  {sec['title'][:50]}")
    finally:
        for s in sources:
            s.close()
        _assemble(project, plan, reqs, failed, time.time() - t_start)
    if failed:
        raise RuntimeError(f"{len(failed)} batch(es) failed - run the stage again to retry them "
                           "(finished batches are kept).")
    return ["sections/preview.md", "sections/vendor_inputs.csv", "sections/compliance.json",
            "sections/generation_report.json"]


# ================================================================== assemble
def _evidence_needed(text: str) -> str:
    """Only the *additional* sentences that say what document proves the requirement
    ('Supporting document can be ...', 'Bidder to provide declaration ...'). Single-sentence
    items return '' so the matrix does not just repeat the requirement."""
    sents = re.split(r"(?<=[.!?])\s+", text.strip())
    keep = [s for s in sents[1:] if re.search(
        r"supporting document|documentary evidence|declaration|certificate|affidavit|"
        r"evidence|proof|letter ?head|registration|bidder to provide|submit", s, re.I)]
    return " ".join(keep)


def _assemble(project, plan: dict, reqs: dict, failed: list, seconds: float) -> None:
    out = project.path("sections")
    raw = out / "raw"
    sections_out, flag_count, inputs_rows = [], Counter(), []
    n_resp = n_ph = 0
    for sec in plan["sections"]:
        responses = []
        for p in sorted(raw.glob(f"{sec['id']}-b*.json")):
            b = json.loads(p.read_text(encoding="utf-8"))
            ev_ids = [e["chunk_id"] for e in b["evidence"]]
            for r in b["responses"]:
                req = reqs[r["requirement_id"]]
                responses.append({**r, "title": req["title"], "priority": req["priority"],
                                  "requirement_text": req["text"],
                                  "requirement_pages": [req["sources"][0]["page_start"],
                                                        req["sources"][0]["page_end"]],
                                  "evidence_chunks": ev_ids})
                for f in r["flags"]:
                    flag_count[f.split(":")[0]] += 1
                n_ph += r["approach"].count(PH)
                for item in r["vendor_inputs"]:
                    inputs_rows.append([r["requirement_id"], sec["title"], item])
        if not responses:
            continue
        ov = raw / f"{sec['id']}-overview.json"
        overview = json.loads(ov.read_text(encoding="utf-8"))["overview"] if ov.exists() else ""
        n_resp += len(responses)
        s_out = {"id": sec["id"], "title": sec["title"], "overview": overview, "responses": responses}
        sections_out.append(s_out)
        (out / f"{sec['id']}.json").write_text(json.dumps(s_out, ensure_ascii=False, indent=1),
                                               encoding="utf-8")

    compliance = [{"requirement_id": i, "title": reqs[i]["title"], "requirement_text": reqs[i]["text"],
                   "category": reqs[i]["category"], "priority": reqs[i]["priority"],
                   "pages": [reqs[i]["sources"][0]["page_start"], reqs[i]["sources"][0]["page_end"]],
                   "kind": compliance_kind(reqs[i]["text"]),
                   "evidence_required": _evidence_needed(reqs[i]["text"]),
                   "response": ("[VENDOR TO CONFIRM: accept this bid term]"
                                if compliance_kind(reqs[i]["text"]) == "acknowledge"
                                else "[VENDOR TO CONFIRM]")}
                  for i in plan["compliance"] if i in reqs]
    (out / "compliance.json").write_text(json.dumps(compliance, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
    for c in compliance:
        inputs_rows.append([c["requirement_id"], "Compliance matrix",
                            c["evidence_required"] or
                            ("Confirm acceptance of this bid term" if c["kind"] == "acknowledge"
                             else "Provide response / evidence for this item")])

    with (out / "vendor_inputs.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["requirement_id", "section", "what_the_vendor_must_provide", "your_answer"])
        for row in inputs_rows:
            w.writerow(row + [""])

    (out / "preview.md").write_text(_preview(sections_out, compliance), encoding="utf-8")
    (out / "generation_report.json").write_text(json.dumps({
        "sections_written": len(sections_out), "responses": n_resp,
        "vendor_confirm_placeholders": n_ph, "compliance_items": len(compliance),
        "flags": dict(flag_count), "failed_batches": failed,
        "seconds_this_run": round(seconds)}, indent=2), encoding="utf-8")
    print(f"{n_resp} responses in {len(sections_out)} sections, {len(compliance)} compliance items, "
          f"{n_ph} [VENDOR TO CONFIRM] placeholders, flags: {dict(flag_count)}")


def _preview(sections: list[dict], compliance: list[dict]) -> str:
    lines = ["# Technical Response - DRAFT (RFP-only mode)", "",
             "> Company-specific facts are marked [VENDOR TO CONFIRM]; see vendor_inputs.csv.", ""]
    for n, s in enumerate(sections, start=1):
        lines += [f"## {n}. {s['title']}", "", s["overview"], ""]
        for r in s["responses"]:
            pg = r["requirement_pages"]
            pages = f"p.{pg[0]}" if pg[0] == pg[1] else f"pp.{pg[0]}-{pg[1]}"
            lines += [f"### {r['requirement_id']} - {r['title']}  ({r['priority']}, RFP {pages})", "",
                      f"**Requirement:** {r['requirement_text'].lstrip('•▪●◦○-– ')}", "",
                      f"**Response:** {r['approach']}", ""]
            if r["flags"]:
                lines += [f"*Review flags: {'; '.join(r['flags'])}*", ""]
    def table(title: str, rows: list[dict]) -> list[str]:
        if not rows:
            return []
        out = [f"## {title}", "", "| ID | Requirement | Evidence required | Response |",
               "|---|---|---|---|"]
        for c in rows:
            req = _bare(c["requirement_text"]).replace("|", "/").replace("\n", " ")
            ev = (c["evidence_required"] or "-").replace("|", "/")
            out.append(f"| {c['requirement_id']} | {req} | {ev} | {c['response']} |")
        return out + [""]

    lines += table("Eligibility and Evidence Matrix",
                   [c for c in compliance if c["kind"] == "evidence"])
    lines += table("Bid Terms to Acknowledge",
                   [c for c in compliance if c["kind"] == "acknowledge"])
    return "\n".join(lines) + "\n"