"""Phase 6a - Fast & Complete Requirement Extraction (Qwen3-14B via Ollama/vLLM).

Outputs in <job>/requirements/:
    raw/gNNNN.json            per-group LLM picks (resume: matching key is skipped)
    requirements.json         final structured list
    requirements.csv          same, for human review in Excel
    requirements_report.json  counts, skipped chunks, failures, items needing review
"""
from __future__ import annotations

import csv
import difflib
import hashlib
import json
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from rfp_sys.core import llm
from rfp_sys.config import SETTINGS

VERSION = "v5-clean-atomic-extract-rejoin4"
GROUP_TOKENS = 900

CATEGORIES = [
    "functional", "technical", "security", "integration", "performance_sla",
    "support_maintenance", "training", "data_migration", "compliance_legal",
    "eligibility_qualification", "evaluation_criteria", "commercial_pricing",
    "submission_procedure", "contract_term", "context", "other",
]

# Minimal 2-field schema (same speed as keypoints.py): priority, title & lead-in context are resolved in Python
SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "category": {"type": "string", "enum": CATEGORIES},
                },
                "required": ["id", "category"],
            },
        }
    },
    "required": ["picks"],
}

SYSTEM = (
    "You extract actionable requirements, eligibility conditions, evaluation rules, "
    "SLA targets, pricing items, and technical specifications from tender (RFP) excerpts "
    "for a vendor writing a bid proposal. Select every valid numbered item without omitting "
    "requirements or inventing anything. Respond with JSON only."
)

PROMPT = """Below are numbered lines from an RFP document. Lines starting with ## show the chunk ID, section path, and page numbers.

Select EVERY numbered item that defines an actionable requirement, capability, deliverable, SLA metric, eligibility rule, evaluation scoring criterion, pricing line item, submission rule, or contract term that the vendor/system must address or comply with.

Selection rules:
1. Extract ALL valid requirements—do not stop early and do not omit module capabilities, hosting/VM specs, SLA penalties, eligibility thresholds, or financial rate items.
2. Exclude pure headings/titles, table column headers, qualitative evaluation rubric descriptions (e.g. "Largely meets 70%", "Not addressed 0%"), blank form rows, tutorial URLs, and cross-reference pointers ("See Form Under ...").
3. Use category "context" ONLY for pure project background/purpose statements with no binding obligation.
4. Assign each selected item the best category from: {categories}.

Return {{"picks": [{{"id": <number>, "category": "<category>"}}, ...]}}. If none qualify, return {{"picks": []}}.

Items:
{text}"""


# ---------------------------------------------------------------- section & noise filters
# Skip pure boilerplate/blank-form sections while KEEPING Procurement Notice, BDS,
# Eligibility Criteria, Evaluation Criteria, Scope/Specs, SCC (custom Inspections/VAPT/
# LD/Performance Guarantee), Integrity Pact, and Annexes A/B/C.
SKIP_PARTS_RE = re.compile(
    r"^(?:table of contents|instructions to bidders|general conditions of contract|"
    r"bid securing declaration|contract form|performance guarantee form|procurement forms)$",
    re.I,
)

NON_TECH_SECTION_RE = re.compile(
    r"\b(?:"
    r"instructions?\s+to\s+bidders?|\bitb\b|"
    r"general\s+conditions\s+of\s+contract|\bgcc\b|"
    r"bid\s+securing\s+declaration|contract\s+form|performance\s+guarantee\s+form|"
    r"procurement\s+forms|table\s+of\s+contents|"
    r"fraudulent\s+&\s+corrupt|grievance\s+redressal|blacklisting|arbitration|"
    r"force\s+majeure|entire\s+agreement|notices\b|witness\s+whereof"
    r")\b",
    re.I,
)

# High-value sections that must NEVER be dropped even if broader keywords appear
MUST_KEEP_SECTION_RE = re.compile(
    r"\b(?:"
    r"procurement\s+notice|invitation\s+(?:to|for)\s+bids?|"
    r"bids?\s+data\s+sheet|\bbds\b|eligibility\s+criteria|qualification\s+criteria|evaluation\s+criteria|"
    r"required\s+services|services?\s+specifications?|technical\s+specifications?|technical\s+requirements?|"
    r"functional\s+requirements?|system\s+requirements?|statement\s+of\s+(?:work|requirements)|"
    r"terms\s+of\s+reference|\btor\b|\bsow\b|schedule\s+of\s+requirements|scope\s+of\s+work|brief\s+description|"
    r"managed\s+hosting|active-passive|disaster[- ]recovery|security\s+management|"
    r"backup|monitoring|application\s+maintenance|hosting\s+platform|software\s+requirements|"
    r"price\s+schedule|bill\s+of\s+quantit(?:y|ies)|\bboq\b|delivery\s+schedule|payment\s+terms|"
    r"special\s+conditions\s+of\s+contract|\bscc\b|inspections?\s*&\s*tests?|"
    r"cybersecurity|vulnerability\s+assessment|vapt|integrity\s+pact|"
    r"annex(?:ure)?[- ]?[a-z0-9]|appendix[- ]?[a-z0-9]|schedule[- ]?[a-z0-9]|\bsla\b|financial\s+proposal"
    r")\b",
    re.I,
)

# Broaden CUE_RE for multi-currency and enterprise software/network metrics
CUE_RE = re.compile(
    r"\b(shall|must|should|will|required?|requirements?|mandatory|provide[sd]?|support(?:s|ed)?|"
    r"ensure|compliant|compliance|capable|include[sd]?|minimum|at\s+least|maximum|uptime|"
    r"response|resolution|vcpu|ram|ssd|gbps|mbps|tps|iops|pkr|rs\.?|usd|eur|gbp|aed|sar|\$|€|£|"
    r"percent|%|\bdays?\b|\bhours?\b|\bminutes?\b|\bweeks?\b|\bmonths?\b|\byears?\b|"
    r"marks?|scoring|eligible|eligibility|bid\s+security|performance\s+guarantee|liquidated\s+damages|"
    r"deadline|submit|certified?|certification|tier[- ]?(?:iii|iv|3|4)|iso\s*\d+|owasp|vapt)\b",
    re.I,
)

TEMPLATE_RE = re.compile(r"\[(?:insert|indicate|name of|city and country|contract price|reference number)", re.I)
PLACEHOLDER_RE = re.compile(
    r"\[\s*(?:number|insert|indicate|name|date|amount|year|lot\s*\d+\s*title)[^\]]*\]|\[\s*\]|_{4,}|\.{6,}",
    re.I,
)

HEADING_ONLY_RE = re.compile(
    r"^(?:"
    r"lot\s+title\s*:|"
    r"annex(?:ure)?[- ]?[a-z0-9]+(?:\s*[:\-–]\s*[A-Z][\w\s,&()/.-]+)?$|"
    r"format\s+of\s+financial\s+proposal\b|"
    r"procurement\s+and\s+asset\s+management\s+automation$|"
    r"\d+(?:\.\d+)*[\s]+[A-Z][\w\s,&()/’'\"-]+$|"
    r"(?:technical|financial)\s+evaluation\s+(?:criteria|%.*)|"
    r"(?:sr\.?\s*#|s\.?\s*no\.?)\s*[\|\-–]\s*.*|"
    r"(?:positions?\s+without\s+lots|for\s+individual\s+positions|for\s+lots)\s*:?$"
    r")",
    re.I,
)

RUBRIC_ONLY_RE = re.compile(
    r"^(?:fully\s+meets\s+100%|largely\s+meets\s+70%|partially\s+meets\s+40%|not\s+addressed\s+0%|"
    r"technical\s+marks\s+\d+\s+passing\s+marks\s+\d+)\b",
    re.I,
)

POINTER_RE = re.compile(
    r"(?:"
    r"\b(?:specified|stated|defined|mentioned|provided|given|refer)\s+(?:in|under|to)\s+"
    r"(?:the\s+)?(?:bds|scc|bid\s+data\s+sheet|special\s+conditions|itb|annex|following\s+annexures)\b|"
    r"\bsee\s+form\s+under\b|"
    r"^for\s+detailed\s+(?:technical\s+)?(?:specification|scope\s+of\s+work)\s+(?:please\s+)?refer\s+to"
    r")",
    re.I,
)

BOILERPLATE_NOISE_RE = re.compile(
    r"(?:"
    r"e-pak\s+acquisition\s+and\s+disposal\s+system|epads\s+v?2\.0|page\s+\d+\s+of\s+\d+|"
    r"tutorial\s+to\s+explain\s+the\s+registration\s+process|"
    r"qualitative\)\s*\(doc\s+required\)|"
    r"^\(?quantitative\)?\s*\(?doc\s+required\)?$|"
    r"^\s*whereas\s+the\s+procuring\s+agency|"
    r"^\s*in\s+witness\s+whereof|"
    r"^\s*signed,\s*sealed,\s*delivered"
    r")",
    re.I,
)

NOISE_RE = re.compile(
    r"^(?:"
    r"(?i:document\s+required|total\s*\d*\s*\((?:bid\s+)?cost\s*[a-z](?:\s*=\s*[^\)]+)?\)|"
    r"table\s+\d+\s+scope\s+charges|table\s+\d+\s+change\s+request\s+charges|"
    r"s\.?no\.?\s+name\s+of\s+item.*|name\s+of\s+item\s+unit\s+cost.*)|"
    r"\d{1,2}\s+(?:[A-Z][A-Za-z/&-]*\s)+\d{1,3}|"
    r"(?:[A-Za-z/&-]+\s+){1,4}100"
    r")$"
)

# Split sentence boundaries (ignoring "e.g." / "i.e." / "etc.") AND split before inline roman/lettered sub-items
_SENT_BREAK_RE = re.compile(
    r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<=[.!?])\s+(?=[A-Z0-9(\[])"
    r"|(?:(?<=[.!?])\s+|\s+)(?=(?:[ivx]{1,4}|[a-z])\)\s+[A-Z])"
)


def _is_table(text: str) -> bool:
    return "|---" in text or text.count("|") > 0.04 * len(text)


def _is_noise(text: str) -> bool:
    clean = " ".join(text.split())
    if not clean or clean.endswith(":"):
        return True
    if re.fullmatch(r"[\W_]+", clean):
        return True
    if NOISE_RE.match(clean) or HEADING_ONLY_RE.match(clean) or RUBRIC_ONLY_RE.match(clean):
        return True
    if PLACEHOLDER_RE.search(clean) or POINTER_RE.search(clean) or BOILERPLATE_NOISE_RE.search(clean):
        return True
    return False


def _is_short_bullet(text: str) -> bool:
    """Detect short 1-5 word noun-phrase bullets (e.g. 'Call Centers', 'Staff member') that lack standalone meaning."""
    clean = " ".join(text.split()).rstrip(".")
    words = clean.split()
    if len(words) >= 6:
        return False
    # Keep short items only if they contain concrete numbers/units/acronyms of substance (e.g., "180 Days", "PKR 500,000")
    if re.search(r"\d+(?:\.\d+)?\s*(?:%|days?|hours?|minutes?|weeks?|months?|years?|mbps|gbps|gb|tb|vcpu|ghz|pkr|rs)", clean, re.I):
        return False
    return True


# A wrapped line that ends on a dangling word (e.g. "...preferably on" / "google maps.") continues on the next line,
# also across a page break. Without this the short second half was dropped as an orphan fragment.
_DANGLING_END_RE = re.compile(
    r"\b(?:on|of|to|and|or|the|for|in|with|a|an|as|by|at|from|is|are|per|their|its|any|all|that|which|be|"
    r"shall|must|should|will)$",
    re.I,
)
_PAGE_NO_RE = re.compile(r"\d{1,3}")
_NEW_ITEM_RE = re.compile(r"^(?:[-•●▪◦○✓✔|]|\d+[.)]\s|[a-z]\)\s|[ivx]{1,4}\)\s)", re.I)
# A wrapped bullet that the chunker wrote as a table: "| • | text ... on |" followed by "|  | google maps. |"
# (empty first cell = continuation of the row above).
_TABLE_CONT_RE = re.compile(r"^\|(?:\s*\|)+\s*([^|]+?)\s*\|?\s*$")
_INLINE_BULLET_RE = re.compile(r"\s[•●▪◦○✓✔]\s")


def _rejoin_wrapped(texts: list[str]) -> list[str]:
    """Join a line that ends on a dangling word with the next real line, inside a chunk and from one chunk
    (page) to the next. Blank lines and bare page numbers in between are ignored."""
    lines_per = [t.split("\n") for t in texts]
    last = None
    for ci, lines in enumerate(lines_per):
        for li, raw in enumerate(lines):
            s = raw.strip()
            if not s or _PAGE_NO_RE.fullmatch(s):
                continue
            if last:
                prev = lines_per[last[0]][last[1]].rstrip()
                tm = _TABLE_CONT_RE.match(s)
                if tm and prev.startswith("|"):
                    # table row continuing the row above: join only if that row ends on a dangling word
                    if _DANGLING_END_RE.search(prev.rstrip(" |")):
                        cell = tm.group(1).strip()
                        bm = _INLINE_BULLET_RE.search(cell)   # the cell may also hold the next bullets: join only the first part
                        head, rest = (cell[:bm.start()], cell[bm.end():]) if bm else (cell, "")
                        lines_per[last[0]][last[1]] = prev.rstrip(" |") + " " + head.strip() + " |"
                        lines[li] = ("|  |  | " + rest.strip() + " |") if rest.strip() else ""
                        continue
                elif not _NEW_ITEM_RE.match(s) and _DANGLING_END_RE.search(prev):
                    lines_per[last[0]][last[1]] = prev + " " + s
                    lines[li] = ""
                    continue
            last = (ci, li)
    return ["\n".join(ls) for ls in lines_per]


def select_chunks(
    chunks: list[dict],
    include_all: bool = False,
    technical_only: bool = False,
) -> tuple[list[dict], dict]:
    """Select chunks in strict document order.

    Defaults to technical_only=False so BDS, Eligibility, Evaluation, Scope/Specs,
    SCC, Integrity Pact, and Annexes A/B/C are all included while ITB/GCC/blank forms
    are filtered out.
    """
    selected, skipped = [], Counter()
    for c in chunks:
        part = (c.get("part") or "").strip()
        sec = " > ".join(c.get("section_path") or [])
        combined_loc = f"{part} > {sec}".strip(" >")
        txt = c.get("text", "")

        if not include_all:
            is_must_keep = bool(MUST_KEEP_SECTION_RE.search(combined_loc))
            if SKIP_PARTS_RE.match(part) and not is_must_keep:
                skipped["boilerplate section (ITB / GCC / blank forms / TOC)"] += 1
                continue
            if NON_TECH_SECTION_RE.search(combined_loc) and not is_must_keep:
                skipped["non-actionable legal/procedural boilerplate (ITB / GCC / forms)"] += 1
                continue
            if technical_only and not re.search(
                r"\b(?:required\s+services|services?\s+specifications?|scope\s+of\s+work|brief\s+description|"
                r"managed\s+hosting|active-passive|security\s+management|backup|monitoring|application\s+maintenance|"
                r"hosting\s+platform|software\s+requirements|annex(?:ure)?[- ]?[a-z0-9]|inspections?\s*&\s*tests?|"
                r"cybersecurity|vapt)\b",
                combined_loc,
                re.I,
            ):
                skipped["non-technical section (technical_only=True)"] += 1
                continue

        if len(TEMPLATE_RE.findall(txt)) >= 2 and not MUST_KEEP_SECTION_RE.search(combined_loc):
            skipped["form template ([insert ...])"] += 1
        elif c.get("est_tokens", 0) < 8:
            skipped["too short"] += 1
        elif not CUE_RE.search(txt) and c.get("est_tokens", 0) < 35:
            skipped["no requirement wording"] += 1
        else:
            selected.append(c)
    return selected, dict(skipped)


def _ends_dangling(text: str) -> bool:
    """True when the last real line of a chunk stops on a dangling word, i.e. its sentence goes on in the next chunk."""
    lines = [l.strip() for l in text.split("\n") if l.strip() and not _PAGE_NO_RE.fullmatch(l.strip())]
    return bool(lines) and bool(_DANGLING_END_RE.search(lines[-1].rstrip(" |")))


def _continues_list(prev: str, text: str) -> bool:
    """True when a chunk opens with the same list heading ("Key Deliverables ? ...") as the chunk before it."""
    m = re.match(r"([^?\n]{4,60}?)[ \t]+\?[ \t]", text)
    return bool(m) and m.group(1) in prev


def make_groups(chunks: list[dict], max_tokens: int = GROUP_TOKENS) -> list[list[dict]]:
    """Batch chunks into smaller, evenly balanced groups (~900 tokens) so workers finish fast.
    A group is not closed on a chunk whose last line is cut mid-sentence: its continuation is in the next chunk."""
    groups, cur, t = [], [], 0
    for c in chunks:
        if cur and t + c.get("est_tokens", 0) > max_tokens and not _ends_dangling(cur[-1].get("text", "")) \
                and not _continues_list(cur[-1].get("text", ""), c.get("text", "")):
            groups.append(cur)
            cur, t = [], 0
        cur.append(c)
        t += c.get("est_tokens", 0)
    if cur:
        groups.append(cur)
    return groups


# a bullet glyph the PDF parser could not read comes through as a lone "?" between list items
_Q_BULLET_RE = re.compile(r"[ \t]+\?(?=[ \t]+[A-Z0-9]|[ \t]*$)", re.M)


def split_units(group: list[dict]) -> list[dict]:
    """Split chunks into atomic numbered units, grouping short colon-led sub-bullets into
    self-contained lines instead of emitting 2-word orphan fragments."""
    units: list[dict] = []
    cleaned = []
    for c in group:
        # Clean PDF private-use glyphs and rejoin lines ending with e.g./i.e.
        t = re.sub(r"[\uf000-\uf8ff]+", " ", c.get("text", ""))
        if len(_Q_BULLET_RE.findall(t)) >= 2:
            t = _Q_BULLET_RE.sub("\n• ", t)
        cleaned.append(re.sub(r"\b(e\.g\.|i\.e\.)\s*\n+\s*", r"\1 ", t))
    cleaned = _rejoin_wrapped(cleaned)
    prev_leadin = ""
    for c, raw_text in zip(group, cleaned):
        # a bulleted list cut by the chunker: the next chunk repeats only the heading, not the "... shall include:" lead-in
        head = raw_text.split("\n", 1)[0].strip()
        active_leadin = prev_leadin if head and "\n• " in raw_text and prev_leadin.startswith(head) else ""
        if active_leadin:
            raw_text = raw_text.split("\n", 1)[-1]
        pending_bullets: list[str] = []

        def flush_bullets() -> None:
            nonlocal pending_bullets
            if pending_bullets and active_leadin:
                joined = f"{active_leadin} " + "; ".join(pending_bullets)
                if not _is_noise(joined):
                    units.append({"text": joined, "chunk": c, "context": ""})
            pending_bullets = []

        for raw_line in raw_text.split("\n"):
            line = " ".join(raw_line.split()).strip()
            if not line or re.fullmatch(r"\|[-| :]+\|", line):
                continue
            if line.startswith("|"):
                flush_bullets()
                cells = [x.strip() for x in line.strip("|").split("|") if x.strip()]
                if not cells:
                    continue
                parts = [" - ".join(cells)]
            else:
                cleaned_line = re.sub(r"^[-•●▪◦○✓✔]\s*", "", line)
                if cleaned_line.endswith(":"):
                    flush_bullets()
                    active_leadin = cleaned_line
                    continue
                parts = [s.strip() for s in _SENT_BREAK_RE.split(cleaned_line) if s.strip()]

            for s in parts:
                s = re.sub(r"^[-•●▪◦○✓✔]\s*", "", s).strip()
                if len(s) < 6:
                    continue
                if s.endswith(":"):
                    flush_bullets()
                    active_leadin = s
                    continue
                if _is_noise(s):
                    continue
                if re.match(r"^\d+\.\d+", s):
                    flush_bullets()
                    active_leadin = ""

                # Group short noun-phrase sub-bullets under their active colon lead-in
                if active_leadin and _is_short_bullet(s):
                    pending_bullets.append(s.rstrip("."))
                    continue

                flush_bullets()
                if _is_short_bullet(s) and not active_leadin:
                    # Skip detached 2-word fragments with no lead-in stem
                    continue
                units.append({"text": s, "chunk": c, "context": active_leadin})

        flush_bullets()
        prev_leadin = active_leadin or prev_leadin
    return units


def render_units(units: list[dict]) -> str:
    """Render numbered units with chunk headers and active lead-in context."""
    out, cur, last_ctx = [], None, ""
    for n, u in enumerate(units, start=1):
        c = u["chunk"]
        if c["chunk_id"] != cur:
            cur = c["chunk_id"]
            last_ctx = ""
            pg = c["page_start"] if c["page_start"] == c["page_end"] else f"{c['page_start']}-{c['page_end']}"
            out.append(f"## {cur} | {' > '.join(c['section_path']) or c.get('part') or '(no section)'} | p.{pg}")
        if u["context"] and u["context"] != last_ctx:
            last_ctx = u["context"]
            out.append(f"Context: {last_ctx}")
        out.append(f"[{n}] {u['text']}")
    return "\n".join(out)


def _group_key(group: list[dict]) -> str:
    raw = VERSION + "|" + "|".join(c["chunk_id"] for c in group)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


# ------------------------------------------------------------ deterministic priority & verification
RFP_HIGH_TAG_RE = re.compile(r"(?:^|[\s\-–—])High\s*$", re.I)
RFP_LOW_TAG_RE = re.compile(r"(?:^|[\s\-–—])Low\s*$", re.I)

MAND_RE = re.compile(
    r"\b(shall|must|required|mandatory|need to|needs to|disqualified|rejected\s+outright|"
    r"rejected\s+straight\s+away|comply\s+fully)\b"
    r"|\b(?:vendor|bidder|contractor|firm|selected\s+company)\b[^.]{0,50}\bwill\b",
    re.I,
)
COND_RE = re.compile(r"\b(where\s+available|if\s+available|where\s+applicable|if\s+applicable|if\s+and\s+when\s+required)\b", re.I)
RECO_RE = re.compile(r"\b(should|expected\s+to|ought\s+to)\b", re.I)
OPT_RE = re.compile(r"\b(?:bidder|vendor|firm)\s+may\b|\boptional\b|\bdesirable\b|\bpreferably\b", re.I)


def final_priority(text: str, context: str = "", category: str = "") -> tuple[str, str]:
    """Determine priority deterministically from RFP tags, wording, category, and parent lead-in context."""
    if RFP_HIGH_TAG_RE.search(text):
        return "mandatory", "rfp_tag"
    if RFP_LOW_TAG_RE.search(text):
        return "optional", "rfp_tag"

    # Context/background rows should be informational unless they contain a binding obligation
    if category == "context" and not MAND_RE.search(text):
        return "informational", "category_rule"

    if COND_RE.search(text):
        return "conditional", "rule"
    if MAND_RE.search(text):
        return "mandatory", "rule"
    if OPT_RE.search(text):
        return "optional", "rule"
    if context and MAND_RE.search(context):
        return "mandatory", "context_rule"
    if RECO_RE.search(text):
        return "recommended", "rule"
    if context and RECO_RE.search(context):
        return "recommended", "context_rule"
    return "informational", "default"


def _norm(s: str) -> str:
    s = s.replace("‑", "-").replace("‐", "-").replace("’", "'")
    s = re.sub(r"^[\s•▪●◦○✓✔\-–]+", "", s)
    # Strip leading SLA/section label prefixes like "24/7/365 Help-Desk Services: " or "Data Portability: "
    s = re.sub(r"^[A-Z0-9][A-Za-z0-9/\s-]{2,40}:\s+", "", s)
    return re.sub(r"[^a-z0-9%.]+", " ", s.lower()).strip()


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9%]", "", s.lower())


def verify_quote(text: str, chunk_text: str) -> bool:
    """Verify quote verbatim against source chunk (supports semicolon-joined grouped bullets)."""
    c = _compact(chunk_text)
    if not c:
        return False
    parts = [p.strip() for p in text.split(";") if p.strip()]
    if len(parts) > 1:
        verified_chars, total_chars = 0, 0
        for p in parts:
            qp = _compact(p)
            if not qp:
                continue
            total_chars += len(qp)
            if qp in c:
                verified_chars += len(qp)
            else:
                blocks = difflib.SequenceMatcher(None, qp, c, autojunk=False).get_matching_blocks()
                verified_chars += sum(b.size for b in blocks)
        return total_chars > 0 and (verified_chars / total_chars) >= 0.92

    q = _compact(text)
    if not q:
        return False
    if q in c:
        return True
    blocks = difflib.SequenceMatcher(None, q, c, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks) >= 0.94 * len(q)


def review_flags(text: str, verified: bool) -> list[str]:
    flags = []
    if not verified:
        flags.append("unverified_quote")
    t = text.strip().lstrip("-•●▪✓✔ ").strip()
    if t and (t[0].islower() or len(t) < 20):
        flags.append("fragment")
    return flags


_STOPWORDS = {
    "the", "and", "of", "to", "in", "for", "with", "all", "on", "at", "as", "be",
    "a", "an", "or", "by", "shall", "must", "should", "vendor", "vendors", "system",
    "solution", "provide", "provision", "ensure", "including",
}


def _tokens(s: str) -> set[str]:
    return set(_norm(s).split()) - _STOPWORDS


def _nums(s: str) -> set[str]:
    return {f"{float(x):g}" for x in re.findall(r"\d+(?:\.\d+)?", s.replace(",", ""))}


# "P2-M1", "FR-12", "Phase 2": two lines that name different milestones, items or phases are never the same fact
_LABEL_RE = re.compile(r"\b[A-Z]{1,4}\d?-[A-Z]?\d+\b|\bphase\s*\d+\b", re.I)


def _is_duplicate(a: str, b: str) -> bool:
    """Is b (a later line) a repeat of a (already kept)? Catches Annex SLA summaries; keeps distinct numbers."""
    la = {" ".join(x.lower().split()) for x in _LABEL_RE.findall(a)}
    lb = {" ".join(x.lower().split()) for x in _LABEL_RE.findall(b)}
    if la and lb and la != lb:
        return False
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    na, nb = _nums(a), _nums(b)
    if na != nb:
        if nb and nb <= na:           # b may be dropped only if it adds no number of its own
            shared = len(ta & tb)
            return shared >= 4 and shared / min(len(ta), len(tb)) >= 0.72
        return False
    jaccard = len(ta & tb) / len(ta | tb)
    overlap_min = len(ta & tb) / min(len(ta), len(tb))
    return jaccard >= 0.72 or (len(ta & tb) >= 5 and overlap_min >= 0.75)


def _make_title(text: str) -> str:
    """Create a clean, non-truncated title without ending on dangling articles/prepositions."""
    dangling = {
        "a", "an", "the", "of", "to", "in", "for", "on", "with", "by", "and", "or",
        "is", "are", "shall", "must", "will", "should", "that", "which", "as", "at",
    }
    words = [w for w in re.sub(r"[^\w\s/-]", "", text).split() if w]
    sub = words[:8]
    while len(sub) > 3 and sub[-1].lower() in dangling:
        sub.pop()
    return " ".join(sub)[:90]


# --------------------------------------------------------------- LLM stage
def extract_group(units: list[dict]) -> list[dict]:
    prompt = PROMPT.format(
        categories=", ".join(CATEGORIES),
        text=render_units(units),
    )
    data = llm.chat_json(
        [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
        SCHEMA,
    )
    return data.get("picks", [])


# Safety net: the LLM sometimes skips a long module block (e.g. the whole E-Library "Core Functions" cell).
# A long unit with requirement wording that the LLM did not pick is kept anyway and flagged "auto_kept" for review.
_FORCE_MIN_CHARS = 500
_FORCE_CUE_RE = re.compile(r"\b(?:shall|must|should|system|provide[sd]?|support(?:s|ed)?|include[sd]?|ensure|require[sd]?)\b", re.I)


_MILESTONE_RE = re.compile(r"^(?:[A-Z]{1,3}\d?-M\d+|milestone\s*\d+)\b", re.I)   # timeline rows are always kept


def _should_force_keep(text: str) -> bool:
    t = " ".join(text.split())
    if _MILESTONE_RE.match(t):
        return True
    return len(t) >= _FORCE_MIN_CHARS and bool(_FORCE_CUE_RE.search(t)) and not _is_noise(t) and not _is_table(t)


def _resolve_picks(picks: list[dict], units: list[dict]) -> list[dict]:
    """Map LLM-selected unit IDs back to their exact source chunks, text, and auto-detected context."""
    out: list[dict] = []
    seen_ids: set[int] = set()
    picked = {p.get("id") for p in picks if isinstance(p.get("id"), int)}
    forced = {n for n, u in enumerate(units, start=1) if n not in picked and _should_force_keep(u["text"])}
    if forced:  # keep document order: merge the forced units into the picks by unit number
        picks = sorted(
            list(picks) + [{"id": n, "category": "functional", "_forced": True} for n in forced],
            key=lambda x: x["id"] if isinstance(x.get("id"), int) else 0,
        )
    for p in picks:
        uid = p.get("id")
        if not isinstance(uid, int) or not (1 <= uid <= len(units)) or uid in seen_ids:
            continue
        seen_ids.add(uid)
        u = units[uid - 1]
        text = u["text"]
        if len(text) < 12 or _is_noise(text) or _is_table(text):
            continue

        ctx = u["context"] if _norm(u["context"]) != _norm(text) else ""
        cat = p.get("category") if p.get("category") in CATEGORIES else "other"
        chunk = u["chunk"]
        out.append({
            "title": _make_title(text),
            "text": text,
            "category": cat,
            "context": ctx,
            "chunk": chunk,
            "quote_verified": verify_quote(text, chunk["text"]),
            "forced": bool(p.get("_forced")),
        })
    return out


def _load_chunks(project) -> list[dict]:
    return [
        json.loads(l)
        for l in project.path("chunks", "chunks.jsonl").read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]


def plan(project, include_all: bool = False, technical_only: bool = False) -> None:
    chunks = _load_chunks(project)
    selected, skipped = select_chunks(chunks, include_all=include_all, technical_only=technical_only)
    groups = make_groups(selected)
    raw = project.path("requirements", "raw")
    done = sum(
        1 for i, g in enumerate(groups, start=1)
        if (raw / f"g{i:04d}.json").exists()
        and json.loads((raw / f"g{i:04d}.json").read_text(encoding="utf-8")).get("key") == _group_key(g)
    )
    print(
        f"{len(chunks)} chunks: {len(selected)} selected into {len(groups)} balanced LLM calls "
        f"({done} already done), {len(chunks) - len(selected)} skipped"
    )
    for reason, n in skipped.items():
        print(f"  skipped {n:>3}  {reason}")


def extract_requirements(
    project,
    limit: int | None = None,
    include_all: bool = False,
    technical_only: bool = False,
) -> list[str]:
    chunks = _load_chunks(project)
    selected, skipped = select_chunks(chunks, include_all=include_all, technical_only=technical_only)
    todo_chunks = selected[:limit] if limit else selected
    groups = make_groups(todo_chunks)
    units_by_group = [split_units(g) for g in groups]

    out_dir = project.path("requirements")
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"Filtered {len(chunks)} -> {len(todo_chunks)} chunks, "
        f"{sum(map(len, units_by_group))} lines -> {len(groups)} LLM calls",
        flush=True,
    )

    failed: list[dict] = []
    t_start = time.time()
    lock = threading.Lock()
    stop = threading.Event()

    def one(i: int, g: list[dict], units: list[dict]) -> None:
        path = raw_dir / f"g{i:04d}.json"
        key = _group_key(g)
        if stop.is_set() or not units:
            return
        if path.exists():
            try:
                if json.loads(path.read_text(encoding="utf-8")).get("key") == key:
                    return
            except Exception:
                pass
        t0 = time.time()
        try:
            picks = extract_group(units)
        except Exception as e:
            with lock:
                failed.append({"group": i, "chunk_ids": [c["chunk_id"] for c in g], "error": str(e)[:200]})
                print(f"[{i}/{len(groups)}] g{i:04d} FAILED: {str(e)[:100]}", flush=True)
            if isinstance(e, llm.LLMError) and "unreachable" in str(e):
                stop.set()
            return
        path.write_text(
            json.dumps(
                {
                    "key": key,
                    "group": i,
                    "chunk_ids": [c["chunk_id"] for c in g],
                    "model": SETTINGS.llm.model,
                    "picks": picks,
                },
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        with lock:
            project.manifest.set_checkpoint("requirements", "groups_done", len(list(raw_dir.glob("g*.json"))))
            print(
                f"[{i}/{len(groups)}] g{i:04d} ({g[0]['chunk_id']}..{g[-1]['chunk_id']}) -> "
                f"{len(picks)} picks ({time.time() - t0:.0f}s)",
                flush=True,
            )

    jobs = [(i, g, u) for i, (g, u) in enumerate(zip(groups, units_by_group), start=1)]
    workers = SETTINGS.llm.workers
    if workers > 1:
        print(f"Extracting with {workers} parallel LLM workers", flush=True)
        with ThreadPoolExecutor(workers) as ex:
            list(ex.map(lambda j: one(*j), jobs))
    else:
        for j in jobs:
            one(*j)
            if stop.is_set():
                break

    final = _assemble(jobs, raw_dir)
    _write_outputs(project, final, todo_chunks, skipped, failed, time.time() - t_start)
    if failed:
        raise RuntimeError(
            f"{len(failed)} group(s) failed (see requirements_report.json). "
            "Fix the cause (e.g. restart tunnel) and run the stage again - "
            "finished groups are skipped."
        )
    return [
        "requirements/requirements.json",
        "requirements/requirements.csv",
        "requirements/requirements_report.json",
    ]


# --------------------------------------------------------------- assemble (in strict document order)
def _assemble(jobs: list[tuple[int, list[dict], list[dict]]], raw_dir) -> list[dict]:
    reqs: list[dict] = []
    prev_cid = None

    for i, g, units in jobs:
        p = raw_dir / f"g{i:04d}.json"
        if not p.exists():
            continue
        picks = json.loads(p.read_text(encoding="utf-8")).get("picks", [])
        items = _resolve_picks(picks, units)

        for n, it in enumerate(items):
            c = it["chunk"]
            ctx = it.get("context", "")
            cat = it["category"]
            if cat == "contract_term" and re.search(r"turn\W?\s?key", it["text"], re.I):
                cat = "context"
            pri, how = final_priority(it["text"], ctx, cat)
            verified = it["quote_verified"]
            src = {
                "chunk_id": c["chunk_id"],
                "page_start": c["page_start"],
                "page_end": c["page_end"],
                "section_path": c["section_path"],
                "quote_verified": verified,
            }
            last_cid = reqs[-1]["sources"][-1]["chunk_id"] if reqs else None
            if reqs and it["text"][:1].islower() and (last_cid == c["chunk_id"] or n == 0 or last_cid == prev_cid):
                reqs[-1]["text"] += " " + it["text"]
                if not reqs[-1]["sources"][-1]["quote_verified"] and verified:
                    reqs[-1]["sources"][-1]["quote_verified"] = True
                continue
            dup = next((r for r in reqs if _is_duplicate(r["text"], it["text"])), None)
            if dup:
                dup["sources"].append(src)
                continue
            reqs.append({
                "title": it["title"],
                "text": it["text"],
                "category": cat,
                "priority": pri,
                "priority_source": how,
                "context": ctx,
                "sources": [src],
                "_forced": it.get("forced", False),
            })
            prev_cid = c["chunk_id"]

    for n, r in enumerate(reqs, start=1):
        r["id"] = f"REQ-{n:03d}"
        r["flags"] = review_flags(r["text"], any(s["quote_verified"] for s in r["sources"]))
        if r.pop("_forced", False):
            r["flags"].append("auto_kept")
    return [{"id": r.pop("id"), **r} for r in reqs]


def _write_outputs(project, reqs, selected, skipped, failed, seconds) -> None:
    out = project.path("requirements")
    (out / "requirements.json").write_text(
        json.dumps(
            {
                "job_id": project.job_id,
                "model": SETTINGS.llm.model,
                "count": len(reqs),
                "requirements": reqs,
            },
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    with (out / "requirements.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "priority", "category", "title", "text", "context", "pages", "section", "verified", "flags"])
        for r in reqs:
            s = r["sources"][0]
            pages = s["page_start"] if s["page_start"] == s["page_end"] else f"{s['page_start']}-{s['page_end']}"
            w.writerow([
                r["id"],
                r["priority"],
                r["category"],
                r["title"],
                r["text"],
                r["context"],
                pages,
                " > ".join(s["section_path"]),
                all(x["quote_verified"] for x in r["sources"]),
                " ".join(r["flags"]),
            ])
    needs_review = [r["id"] for r in reqs if "unverified_quote" in r["flags"]]
    fragments = [r["id"] for r in reqs if "fragment" in r["flags"]]
    (out / "requirements_report.json").write_text(
        json.dumps(
            {
                "requirements": len(reqs),
                "by_priority": dict(Counter(r["priority"] for r in reqs)),
                "by_category": dict(Counter(r["category"] for r in reqs)),
                "chunks_selected": len(selected),
                "chunks_skipped": skipped,
                "failed_chunks": failed,
                "unverified_quotes_review": needs_review,
                "possible_fragments_review": fragments,
                "seconds_this_run": round(seconds),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        f"{len(reqs)} requirements ({len(needs_review)} unverified quotes, "
        f"{len(fragments)} possible fragments, {len(failed)} chunks failed)"
    )