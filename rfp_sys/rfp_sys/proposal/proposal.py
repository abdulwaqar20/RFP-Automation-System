"""Phase 6 (new) - requirement mapping, KB coverage, gap-only generation, coverage ledger.

    python cli.py run <job> generate --dry-run              # mapping + plan, no LLM
    python cli.py run <job> generate --section 3.6          # one subsection
    python cli.py run <job> generate --section 4            # all of Section 4, one by one
    python cli.py run <job> generate --section 4.2 --redo   # regenerate only that one
    python cli.py run <job> assemble                        # build output/proposal_draft.docx

Per subsection:
  1. approved SCS text (kb.py) is already placed there and is never rewritten;
  2. every mapped requirement is checked against that text (hybrid retrieval + LLM judge):
     covered / partial / not_covered;
  3. only partial and not_covered requirements are written by the LLM, in SCS's voice, using
     RFP evidence; the text is appended after the approved text;
  4. every requirement gets a row in proposal/ledger.json.

Files (<job>/proposal/):
    mapping.json        requirement -> subsection (editable; kept unless --replan)
    <id>.json           one per subsection: decisions, generated paragraphs, inputs hash
    ledger.json/.csv    requirement coverage ledger
    report.json         counts
"""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import os
import pickle
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rfp_sys.proposal import generate as G
from rfp_sys.proposal import kb
from rfp_sys.core import llm
from rfp_sys.config import SETTINGS
from rfp_sys.pipeline.extract import _tokens
from rfp_sys.pipeline.sources import build_evidence, open_sources

PROMPT_VERSION = "p9-1"
CLAIM_PATTERNS = [p for p in G.CLAIM_PATTERNS if p.pattern != r"\b(?:we|our|ours)\b"] + [
    re.compile(r"\b(?:SCS|Sapphire)\b[^.]{0,40}\b(?:has|have|had)\b[^.]{0,40}"
               r"\b(?:experience|delivered|implemented|deployed|clients|projects|years)\b", re.I)]
SPECIAL = {"unplaced", "commercial"}


_VEC_CACHE: dict = {}


def _cache_file() -> Path:
    return Path(SETTINGS.jobs_dir).parent / ".vector_cache.pkl"


def _encode(texts: list[str]):
    """BGE-M3 vectors without the 'Batches' progress bar, cached on disk by text, so the same text is
    never embedded twice (not within a run, not between runs)."""
    import numpy as np
    if not _VEC_CACHE:
        try:
            _VEC_CACHE.update(pickle.loads(_cache_file().read_bytes()))
        except Exception:
            pass
    keys = [hashlib.sha1((SETTINGS.embedding.model_name + "|" + t).encode()).hexdigest() for t in texts]
    miss = [i for i, k in enumerate(keys) if k not in _VEC_CACHE]
    if miss:
        from rfp_sys.pipeline.index import embed_texts
        vecs = embed_texts([texts[i] for i in miss], progress=False)
        for i, v in zip(miss, vecs):
            _VEC_CACHE[keys[i]] = v
        try:
            _cache_file().parent.mkdir(parents=True, exist_ok=True)
            _cache_file().write_bytes(pickle.dumps(_VEC_CACHE))
        except Exception:
            pass
    return np.array([_VEC_CACHE[k] for k in keys])


# Examples next to a [VENDOR TO CONFIRM] (page and Word file). They show only the form of an answer; SCS must
# replace them with its own value. Keep in step with VENDOR_HINTS in frontend.html.
VENDOR_HINTS = [
    (r"retention", "7 years after the record is closed"),
    (r"backup", "daily incremental, weekly full"),
    (r"\bRTO\b|recovery time", "4 hours"),
    (r"\bRPO\b|recovery point", "15 minutes"),
    (r"uptime|availability", "99.5% per month"),
    (r"response[- ]time", "under 3 seconds for 95% of requests"),
    (r"latency", "under 200 ms"),
    (r"throughput", "100 transactions per second"),
    (r"concurrent|number of users", "500 concurrent users"),
    (r"experience|project|client|reference|certif|team|staff", "the exact names, numbers and dates SCS can prove"),
    (r"design|mock|screen", "attach the approved screen designs"),
]
VENDOR_RE = re.compile(r"\[VENDOR TO CONFIRM[^\]]*\]")
VENDOR_ASK = "change this to your value"


def vendor_hint(marker: str) -> str:
    """'<ask>, e.g. "<example>"' for a placeholder, an example chosen from its wording."""
    for rx, ex in VENDOR_HINTS:
        if re.search(rx, marker, re.I):
            return f'{VENDOR_ASK}, e.g. "{ex}"'
    return f"{VENDOR_ASK} (write the exact figure or name)"


def _all_paragraphs(d):
    stack = [d]
    while stack:
        part = stack.pop()
        for p in part.paragraphs:
            yield p
        for t in getattr(part, "tables", []):
            for row in t.rows:
                for cell in row.cells:
                    stack.append(cell)


def _split_run(p, pos: int) -> None:
    """Make a run boundary at character offset pos of paragraph p (copies the run's formatting)."""
    from docx.text.run import Run
    at = 0
    for r in p.runs:
        n = len(r.text)
        if at < pos < at + n:
            new = copy.deepcopy(r._r)
            r._r.addnext(new)
            right = Run(new, p)
            cut = pos - at
            full = r.text
            r.text, right.text = full[:cut], full[cut:]
            return
        at += n


def mark_vendor_placeholders(path) -> int:
    """Word file: every [VENDOR TO CONFIRM ...] is made bold red and followed by a red instruction
    ('change this to your value, e.g. ...'). The bracket text itself is not changed, so searching for it still
    finds every one. Returns how many were marked."""
    import docx
    from docx.shared import RGBColor
    from docx.text.run import Run
    d = docx.Document(str(path))
    done = 0
    for p in _all_paragraphs(d):
        if "[VENDOR TO CONFIRM" not in p.text:
            continue
        spans = [(m.start(), m.end(), m.group(0)) for m in VENDOR_RE.finditer(p.text)]
        for s, e, marker in reversed(spans):                       # last first: earlier offsets stay valid
            _split_run(p, e)
            _split_run(p, s)
            at, last = 0, None
            for r in p.runs:
                n = len(r.text)
                if n and at >= s and at + n <= e:
                    r.font.bold = True
                    r.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)
                    last = r
                at += n
            if last is None:
                continue
            new = copy.deepcopy(last._r)
            last._r.addnext(new)
            hint = Run(new, p)
            hint.text = "  <<" + vendor_hint(marker) + ">>"
            hint.font.bold = False
            hint.font.italic = True
            done += 1
    if done:
        d.save(str(path))
    return done


_LOCK = threading.RLock()

# Writing sends long prompts, which a T4 behind a tunnel cannot take as many at once as the short extraction
# prompts (HTTP 524 after ~100 s of silence). Only this file reads these two; LLM_WORKERS is for requirements.
GEN_WORKERS = max(1, int(os.environ.get("GEN_WORKERS", "2")))      # LLM calls in flight while writing
GEN_PARALLEL = max(1, int(os.environ.get("GEN_PARALLEL", "1")))    # subsections written at the same time
# HTTP 524 = the model took longer than the tunnel allows (~100 s) to answer. Three things keep a call under it:
GEN_BATCH_MAX = max(2, int(os.environ.get("GEN_BATCH_MAX", "6")))          # requirements per call
GEN_BATCH_CHARS = max(1500, int(os.environ.get("GEN_BATCH_CHARS", "3500"))) # characters of requirement text per call
GEN_MAX_TOKENS = max(600, int(os.environ.get("GEN_MAX_TOKENS", "1200")))    # tokens the model may write per call


def _split_batch(batch: list[dict]) -> list[list[dict]]:
    """No call carries more than GEN_BATCH_MAX requirements or GEN_BATCH_CHARS characters of requirement text."""
    if not batch:
        return [batch]
    out, cur, chars = [], [], 0
    for r in batch:
        n = min(len(r.get("text", "")), 600) + 40
        if cur and (len(cur) >= GEN_BATCH_MAX or chars + n > GEN_BATCH_CHARS):
            out.append(cur)
            cur, chars = [], 0
        cur.append(r)
        chars += n
    return out + [cur]


def _is_too_big(e: Exception) -> bool:
    """The answer took too long for the tunnel, or was cut off. A dead tunnel (unreachable) is not that."""
    s = str(e).lower()
    return "unreachable" not in s and any(x in s for x in ("524", "504", "timed out", "valid json"))


def _absorb(last: dict, p: dict, room: int = 1600) -> None:
    """A paragraph over the cap: its requirement ids go to `last`, and its text too while the result stays readable."""
    for i in p.get("requirement_ids", []):
        if i not in last["requirement_ids"]:
            last["requirement_ids"].append(i)
    last["refs"] = "; ".join(dict.fromkeys(x.strip() for x in (last.get("refs", "") + ";" + p.get("refs", "")).split(";") if x.strip()))
    t = (p.get("text") or "").strip()
    if t and "[VENDOR TO CONFIRM" not in t and len(last["text"]) + len(t) < room and last.get("kind") != "list":
        last["text"] = last["text"].rstrip() + " " + t


def _cap_modules(paras: list[dict], n: int) -> list[dict]:
    """Keep at most n body paragraphs under each module heading. The requirement ids of a dropped paragraph move to the
    last kept paragraph of that module, so no requirement loses its answer."""
    if not n:
        return paras
    kept: dict[str, list[dict]] = {}
    out = []
    for p in paras:
        m = (p.get("module") or "").strip()
        if p.get("kind") == "heading" or not m:
            out.append(p)
            continue
        have = kept.setdefault(m, [])
        if len(have) < n:
            have.append(p)
            out.append(p)
            continue
        _absorb(have[-1], p)
    return out


def _lead_in(paras: list[dict], names: dict) -> list[dict]:
    """modules style: the subsection opens with one sentence (module "", kind body, no requirement ids). The model writes it
    in the first module's call; if it is missing (parallel modules, a failed call), the plain sentence is put first."""
    for p in paras:
        if p.get("kind") != "heading" and not (p.get("module") or "").strip() and not p.get("requirement_ids") \
                and (p.get("text") or "").strip():
            return [p] + [q for q in paras if q is not p]
    return [{"text": f"{names['vendor_full']} will develop the modules described below.", "kind": "body", "module": "",
             "requirement_ids": [], "refs": "", "flags": []}] + paras


def _is_lead_in(p: dict) -> bool:
    return p.get("kind") != "heading" and not (p.get("module") or "").strip() and not p.get("requirement_ids") \
        and bool((p.get("text") or "").strip())


def _workers() -> int:
    return min(SETTINGS.llm.workers, GEN_WORKERS)


# Live preview of the paragraph being written (proposal/preview.json, polled by the page); GEN_PREVIEW=false turns it off.
GEN_PREVIEW = os.environ.get("GEN_PREVIEW", "true").lower() != "false"


class _Locked:
    """Wraps a retrieval object (embedded Qdrant, BM25) so threads call it one at a time."""
    def __init__(self, obj):
        self._o = obj

    def __getattr__(self, name):
        attr = getattr(self._o, name)
        if not callable(attr):
            return attr

        def call(*a, **k):
            with _LOCK:
                return attr(*a, **k)
        return call


def _emit(project, event: dict) -> None:
    """Append one progress event to proposal/live.jsonl. The API streams this file, so a
    paragraph can be read while the next batch is still being written."""
    event = {"ts": round(time.time(), 1), **event}
    out = project.path("proposal")
    out.mkdir(parents=True, exist_ok=True)
    with _LOCK, (out / "live.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


CLIENT_SCHEMA = {"type": "object", "properties": {"client_full": {"type": "string"}, "client_short": {"type": "string"},
                                                  "project_name": {"type": "string"}},
                 "required": ["client_full", "client_short", "project_name"]}
CLIENT_SYSTEM = ("You read the first pages of a Request for Proposal. Name the organisation that issues the RFP "
                 "(the procuring client, not a bidder, funder or regulator). Copy its name exactly as the text writes it. "
                 "client_full is the full name. client_short is the short form or abbreviation only if the text itself "
                 "uses one for that organisation (for example in brackets); otherwise repeat the full name. "
                 "project_name is the name of the system or project the RFP asks bidders to deliver, copied exactly "
                 "as the text writes it, without the client's name and without words such as 'RFP' or 'tender for'. "
                 "If the text does not name the client or the project, return empty strings for them.")


def _squash(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def detect_client(project) -> str:
    return detect_names(project).get("client_short", "")


def detect_names(project) -> dict:
    """The client's and the project's name as the model reads them in the first pages of this job's RFP
    (saved in proposal/client_name.json, asked once). A name that is not in the RFP text is dropped."""
    f = project.path("proposal", "client_name.json")
    if f.exists():
        try:
            saved = json.loads(f.read_text(encoding="utf-8"))
            if "project_name" in saved:
                return saved
        except ValueError:
            pass
    p = project.path("chunks", "chunks.jsonl")
    if not p.exists():
        return {}
    head, size = [], 0
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            t = json.loads(line).get("text", "")
            head.append(t)
            size += len(t)
            if size >= 5000:
                break
    text = "\n".join(head)[:6000]
    if not text.strip():
        return {}
    try:
        data = llm.chat_json([{"role": "system", "content": CLIENT_SYSTEM},
                              {"role": "user", "content": text}], CLIENT_SCHEMA, num_predict=200)
    except Exception:
        return {}                                       # model not reachable now: ask again next time
    hay = _squash(text)
    full, short = (data.get("client_full") or "").strip(), (data.get("client_short") or "").strip()
    proj = (data.get("project_name") or "").strip()
    name = next((n for n in (short, full) if n and _squash(n) in hay), "")
    out = {"client_short": name, "client_full": full if _squash(full) in hay else "",
           "project_name": proj if _squash(proj) in hay else ""}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def _structure(project=None) -> dict:
    """proposal_structure.json, with the client / vendor / project names of THIS job on top.
    <job>/job_meta.json may set client_short, project_name, vendor_name, vendor_short, vendor_full, project_title,
    proposal_title; without a client_short the model reads the client from the RFP."""
    if project is None:
        return kb.load_structure()
    meta_file = project.path("job_meta.json")
    meta = {}
    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except ValueError as e:
            raise RuntimeError(f"{meta_file} is not valid JSON: {e}") from e
    if not meta.get("client_short") or not meta.get("project_name"):
        found = detect_names(project)
        meta["client_short"] = meta.get("client_short") or found.get("client_short", "")
        meta["project_name"] = meta.get("project_name") or found.get("project_name", "")
    kb.set_overrides(meta)
    base = kb.load_structure()
    ov_file = project.path("structure_overrides.json")      # settings that fit only THIS RFP
    if ov_file.exists():
        try:
            ov = json.loads(ov_file.read_text(encoding="utf-8-sig")).get("subsections", {})
        except ValueError as e:
            raise RuntimeError(f"{ov_file} is not valid JSON: {e}") from e
        for s in base["sections"]:
            for x in s["subsections"]:
                x.update(ov.get(x["id"], {}))
    short = str(base.get("client_short") or "")
    if not short or "{" in short:
        base = {**base, "client_short": "the client"}
    return base


def _subs(structure: dict) -> dict[str, dict]:
    out = {}
    for s in structure["sections"]:
        for sub in s["subsections"]:
            out[sub["id"]] = {**sub, "section": s["id"], "section_title": s["title"]}
    return out


def _load_requirements(project) -> dict[str, dict]:
    return G._load_requirements(project)


def _ref(r: dict) -> str:
    s = r["sources"][0]
    pg = f"p.{s['page_start']}" if s["page_start"] == s["page_end"] else f"pp.{s['page_start']}-{s['page_end']}"
    return f"{r['id']} · RFP {pg}"


_INFO_KEEP_CATEGORIES = {"functional", "technical", "context", "integration", "security",
                         "support_maintenance", "training", "performance_sla"}


# a numbered annex that is one module of the system, e.g. "2 AI-Enabled Human Resource Management System"
_MODULE_PATH_RE = re.compile(r"^(?:annex(?:ure)?[\s-]*\w{1,3}\W+|\d{1,2}\s+).*\b(?:system|platform|module|portal|automation)\b", re.I)


# headings under which an RFP describes what the vendor must build, even in lines without "shall" or "must"
_SCOPE_PATH_RE = re.compile(r"scope of (?:the )?(?:work|services|assignment)|functional (?:requirements?|specifications?)|"
                            r"software requirements?|terms of reference|statement of work|^(?:\d+\.\s*)?phase\s*\d+\s*:", re.I)


# an SLA line that sets a time limit is binding even without "shall": "Major issues: Response within 1 hour"
_SLA_TARGET_RE = re.compile(r"\b(?:response|resolution|resolved|completed)\b[^.]{0,40}\bwithin\s+\d+", re.I)
# the part of an RFP that states the work, where a security or integration line is scope even without "shall"
_SPEC_PATH_RE = re.compile(r"Special Conditions of Contract|Technical Specification", re.I)
_BID_PATH_RE = re.compile(r"Evaluat|Eligib|Qualificat|Data Sheet|Bid", re.I)


def classify(r: dict) -> tuple[str, str]:
    cat, pri, text = r["category"], r["priority"], r["text"]
    if pri == "informational":
        # Descriptive module bullets (no shall/must) in the Technical Specifications
        # annex are still scope the vendor must deliver: keep them as technical input.
        _path = " > ".join(r["sources"][0].get("section_path") or [])
        if cat in _INFO_KEEP_CATEGORIES and "Technical Specification" in _path:
            return "tech", ""
        if cat in _INFO_KEEP_CATEGORIES - {"context"} | {"compliance_legal"} and any(
                _SCOPE_PATH_RE.search(x) or _MODULE_PATH_RE.search(x) for x in r["sources"][0].get("section_path") or []):
            return "tech", ""
        if cat == "performance_sla" and _SLA_TARGET_RE.search(text):
            return "tech", ""
        if cat in ("security", "integration") and _SPEC_PATH_RE.search(_path):
            return "tech", ""
        return "excluded", "informational"
    # a report or deliverable list inside the work description is not a bid evaluation criterion
    where = " > ".join(r["sources"][0].get("section_path") or [])
    if cat == "evaluation_criteria" and not _BID_PATH_RE.search(where) and not G._is_scoring_band(text) \
            and not re.search(r"\bmarks?\b|\bscor", text, re.I):
        return "tech", ""
    if cat in G.COMPLIANCE_CATEGORIES:
        if G._is_scoring_band(text):
            return "excluded", "scoring band"
        if (why := G.non_requirement_reason(text)):
            return "excluded", why
        return "compliance", ""
    if cat in G.TECH_CATEGORIES:
        if len(G._bare(text)) < 40 and r["sources"][0]["section_path"][:1] == ["Bid Data Sheet"]:
            return "compliance", ""
        return "tech", ""
    return "excluded", f"category: {cat}"


def route(r: dict, structure: dict) -> tuple[str, str]:
    text = r["text"]
    path = " > ".join(r["sources"][0]["section_path"])
    for rule in structure["routing"]:
        if rule.get("path") and not re.search(rule["path"], path, re.I):
            continue
        if rule.get("category") and r.get("category") not in rule["category"]:
            continue
        if rule.get("exclude_path") and re.search(rule["exclude_path"], path, re.I):
            continue
        flags = 0 if rule.get("case_sensitive") else re.I
        if rule.get("pattern") and not re.search(rule["pattern"], text, flags):
            continue
        target = rule["to"]
        for sk in structure.get("module_skip") or []:      # RFP groups that are not functional modules
            if target == sk.get("from") and re.search(sk["path"], path, re.I) \
                    and not (sk.get("unless") and re.search(sk["unless"], text, re.I)) \
                    and r.get("category") not in (sk.get("unless_category") or []) \
                    and not (sk.get("unless_path") and re.search(sk["unless_path"], path, re.I)):
                return sk["to"], rule["name"] + " (not a functional module)"
        return target, rule["name"]
    return "unplaced", "no rule matched"


def build_mapping(reqs: dict[str, dict], structure: dict) -> dict:
    subs = {s: [] for s in _subs(structure)}
    out = {"version": 1, "subsections": subs, "unplaced": [], "commercial": [], "compliance": [],
           "excluded": [], "duplicates": {}, "reasons": {}, "placements": {}}
    seen: dict[str, list[tuple[str, set]]] = {}
    for rid, r in reqs.items():
        kind, why = classify(r)
        if kind == "excluded":
            out["excluded"].append({"id": rid, "reason": why})
            continue
        if kind == "compliance":
            out["compliance"].append(rid)
            continue
        target, rule = route(r, structure)
        out["reasons"][rid] = rule
        if target in SPECIAL:
            out[target].append(rid)
            if target == "unplaced":
                out["placements"][rid] = {"status": "unplaced", "source": "none", "reason": "no keyword rule matched"}
            continue
        toks = _tokens(r["text"])
        dup = next((o for o, t in seen.get(target, [])
                    if toks and t and len(toks & t) / len(toks | t) >= 0.6), None)
        if dup:
            out["duplicates"][rid] = dup
            continue
        seen.setdefault(target, []).append((rid, toks))
        subs[target].append(rid)
        out["placements"][rid] = {"status": "placed", "source": "rule", "section": target, "rule": rule}
    _apply_move_out(out, reqs, structure)
    return out


def _sub_query(sub: dict) -> str:
    return " ".join(x for x in (sub["title"], sub.get("purpose", ""), sub.get("query", "")) if x)


def _unit(v):
    import numpy as np
    n = float(np.linalg.norm(v))
    return v / n if n else v


def semantic_fallback(project, m: dict, reqs: dict, structure: dict, apply: bool = False) -> None:
    """Two checks, one report (proposal/semantic_report.csv/.json). Nothing moves unless apply is True.
    1) FALLBACK: every requirement no rule placed is scored against each eligible subsection (title + purpose +
       query + up to SEM_EXAMPLES requirements the rules placed there). Placed only if best >= SEM_MIN and
       best - second >= SEM_GAP, else it stays unplaced.
    2) VERIFY (SEM_VERIFY_SECTIONS): every requirement a rule placed in a checked section is re-scored against
       all subsections; a section is described by its title/purpose/query plus the centroid of the OTHER
       requirements placed there (the requirement itself is left out). KEEP if its own section is the best fit
       (score >= SEM_MIN); MOVE if another section scores >= SEM_MIN and beats it by >= SEM_GAP; UNPLACED if
       nothing reaches SEM_MIN. Fixed-text sections are never a move target."""
    import numpy as np
    cfg = SETTINGS.semantic
    subs = {sid: s for sid, s in _subs(structure).items() if s.get("semantic_target", True)}
    sids = list(subs)
    locked = kb.locked_targets()
    scope_v = cfg.verify.strip().lower()
    scope = set() if scope_v in ("", "none", "off") else set(sids) if scope_v == "all" else \
        {x.strip() for x in scope_v.split(",")}
    todo = [i for i in m["unplaced"] if i in reqs]
    members = {s: [i for i in m["subsections"].get(s, []) if i in reqs] for s in sids}
    checked = [(s, i) for s in sids if s in scope for i in members[s]]
    if not todo and not checked:
        return
    base = _encode([_sub_query(subs[s]) for s in sids])
    rtext = lambda i: reqs[i]["title"] + ". " + reqs[i]["text"]
    rows, seen = [], {s: [(i, _tokens(reqs[i]["text"])) for i in m["subsections"].get(s, [])] for s in sids}

    def settle(rid, cur, dec, why, top, cur_score, kind):
        best = top[0]
        gap = round(best["score"] - (top[1]["score"] if len(top) > 1 else 0), 4)
        rows.append({"id": rid, "kind": kind, "current": cur, "text": reqs[rid]["text"], "proposed": best["section"],
                     "top": top[:cfg.top_n], "score": best["score"], "gap": gap, "current_score": cur_score,
                     "decision": dec, "reason": why})
        return gap

    # ---- 1) fallback for unplaced requirements
    ex_ids: dict[str, list[str]] = {}
    if todo:
        docs = []
        for n, sid in enumerate(sids):
            pool = [i for i in members[sid] if m["placements"].get(i, {}).get("source") == "rule"]
            pool = sorted(pool, key=lambda i: -len(reqs[i]["text"]))[:cfg.example_pool]
            if pool and cfg.examples > 0:
                sc = _encode([rtext(i) for i in pool]) @ base[n]
                pool = [pool[j] for j in np.argsort(-sc)[:cfg.examples]]
            else:
                pool = []
            ex_ids[sid] = pool
            docs.append(_sub_query(subs[sid]) + " Examples: " + " | ".join(reqs[i]["text"][:240] for i in pool))
        sv, rv = _encode(docs), _encode([rtext(i) for i in todo])
        for k, rid in enumerate(todo):
            sc = sv @ rv[k]
            order = np.argsort(-sc)[:max(cfg.top_n, 2)]
            top = [{"section": sids[j], "score": round(float(sc[j]), 4)} for j in order]
            gap = round(top[0]["score"] - top[1]["score"], 4)
            if top[0]["score"] < cfg.min_score:
                dec, why = "unplaced", f"best score {top[0]['score']:.3f} < SEM_MIN {cfg.min_score}"
            elif gap < cfg.min_gap:
                dec, why = "unplaced", (f"gap {gap:.3f} < SEM_GAP {cfg.min_gap} "
                                        f"(ambiguous between {top[0]['section']} and {top[1]['section']})")
            else:
                dec, why = "placed", ""
            toks = _tokens(reqs[rid]["text"])
            if dec == "placed" and toks and any(t and len(toks & t) / len(toks | t) >= 0.6
                                                 for _, t in seen[top[0]["section"]]):
                dec, why = "duplicate", "repeats an earlier requirement of that section"
            if top[0]["section"] in locked and dec == "placed":
                why = "target is a fixed-text section: nothing is generated there (shows as a gap in the ledger)"
            settle(rid, "", dec, why, top, None, "fallback")
            row, best = rows[-1], top[0]["section"]
            pl = {"status": "placed" if dec == "duplicate" else dec, "source": "semantic", "section": best,
                  "score": row["score"], "gap": row["gap"], "top3": row["top"], "reason": why}
            if apply and dec == "placed":
                m["unplaced"].remove(rid)
                m["subsections"][best].append(rid)
                seen[best].append((rid, toks))
                m["placements"][rid] = pl
            elif apply and dec == "duplicate":
                m["unplaced"].remove(rid)
                m["duplicates"][rid] = "semantic:" + best
                m["placements"][rid] = {**pl, "status": "duplicate"}
            elif apply:
                m["placements"][rid] = {**pl, "status": "unplaced"}
            else:
                m["placements"][rid] = {"status": "unplaced", "source": "semantic-dry-run", "proposed": best,
                                        "score": row["score"], "gap": row["gap"], "top3": row["top"],
                                        "reason": why or "dry-run: not applied (use --apply-semantic)"}

    # ---- 2) verify requirements the rules placed
    if checked:
        D = dict(zip(sids, base))
        ids_all = list(dict.fromkeys(i for _, i in checked)) + [i for s in sids if s not in scope for i in members[s]]
        vec = dict(zip(ids_all, _encode([rtext(i) for i in ids_all]))) if ids_all else {}
        sums = {s: (sum(vec[i] for i in members[s] if i in vec) if any(i in vec for i in members[s]) else None)
                for s in sids}
        moves = []
        for s, rid in checked:
            scores = {}
            for t in sids:
                if t in locked and t != s:
                    continue                                   # never move a requirement into a fixed-text section
                v = D[t].copy()
                n = sum(1 for i in members[t] if i in vec) - (1 if t == s else 0)
                if sums[t] is not None and n > 0:
                    cvec = sums[t] - (vec[rid] if t == s else 0)
                    v = _unit(v) + cfg.centroid_weight * _unit(cvec)
                scores[t] = float(_unit(v) @ vec[rid])
            order = sorted(scores, key=lambda t: -scores[t])
            top = [{"section": t, "score": round(scores[t], 4)} for t in order[:max(cfg.top_n, 2)]]
            cur = round(scores.get(s, 0.0), 4)
            best = top[0]
            if best["section"] == s:
                dec, why = "keep", ("" if cur >= cfg.min_score else
                                    f"weak fit: own section is still the best, score {cur:.3f} < SEM_MIN {cfg.min_score}")
            elif best["score"] >= cfg.min_score and best["score"] - cur >= cfg.min_gap:
                dec, why = "move", f"{best['section']} {best['score']:.3f} beats {s} {cur:.3f} by {best['score'] - cur:.3f}"
            elif cur >= cfg.min_score:
                dec, why = "keep", f"{best['section']} scores higher but not by SEM_GAP {cfg.min_gap}"
            else:
                dec, why = "unplaced", f"no section reaches SEM_MIN {cfg.min_score} (own section {cur:.3f})"
            settle(rid, s, dec, why, top, cur, "verify")
            pl = m["placements"].setdefault(rid, {"status": "placed", "source": "rule", "section": s})
            pl["verify"] = {"decision": dec, "current_score": cur, "top3": rows[-1]["top"], "reason": why}
            if dec != "keep":
                moves.append((rid, s, best["section"], dec, why, rows[-1]))
        if apply:
            for rid, s, to, dec, why, row in moves:
                m["subsections"][s].remove(rid)
                toks = _tokens(reqs[rid]["text"])
                if dec == "move":
                    if toks and any(t and len(toks & t) / len(toks | t) >= 0.6 for _, t in seen[to]):
                        m["duplicates"][rid] = "semantic:" + to
                        m["placements"][rid].update({"status": "duplicate", "source": "semantic-verify", "section": to})
                    else:
                        m["subsections"][to].append(rid)
                        seen[to].append((rid, toks))
                        m["placements"][rid].update({"status": "placed", "source": "semantic-verify", "section": to,
                                                     "score": row["score"], "gap": row["gap"], "top3": row["top"],
                                                     "moved_from": s, "reason": why})
                else:
                    m["unplaced"].append(rid)
                    m["placements"][rid].update({"status": "unplaced", "source": "semantic-verify", "section": "",
                                                 "moved_from": s, "reason": why, "top3": row["top"]})

    m["semantic"] = {"applied": apply, "SEM_MIN": cfg.min_score, "SEM_GAP": cfg.min_gap,
                     "verify": sorted(scope), "examples": ex_ids}
    out = project.path("proposal")
    out.mkdir(parents=True, exist_ok=True)
    (out / "semantic_report.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    with (out / "semantic_report.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "check", "current_section", "proposed_section", "decision", "score", "current_score", "gap",
                    "top3", "reason", "text"])
        for r in rows:
            w.writerow([r["id"], r["kind"], r["current"], r["proposed"], r["decision"], r["score"],
                        r["current_score"] if r["current_score"] is not None else "", r["gap"],
                        "; ".join(f"{t['section']}={t['score']}" for t in r["top"]), r["reason"], r["text"]])
    mode = "APPLYING" if apply else "DRY RUN, nothing moved"
    print(f"\nSemantic check (SEM_MIN={cfg.min_score}, SEM_GAP={cfg.min_gap}, verify={cfg.verify}) - {mode}")
    for r in rows:
        if r["kind"] == "verify" and r["decision"] == "keep":
            continue
        t3 = ", ".join(f"{t['section']}={t['score']:.3f}" for t in r["top"])
        src = f"{r['kind']} from {r['current']}" if r["kind"] == "verify" else "fallback (no rule matched)"
        print(f"  {r['id']}  [{r['decision'].upper()}] -> {r['proposed']}  gap {r['gap']:.3f}  {src}  {r['reason']}\n"
              f"      top: {t3}\n      {r['text'][:140]}")
    for kind in ("fallback", "verify"):
        n = Counter(r["decision"] for r in rows if r["kind"] == kind)
        if n:
            print(f"  {kind}: {dict(n)}")
    print("  full table: proposal/semantic_report.csv")


def _routing_sig(structure: dict) -> str:
    """What decides where a requirement goes. If it changes in proposal_structure.json, the plan is rebuilt."""
    keys = {"routing": structure.get("routing"), "module_skip": structure.get("module_skip"),
            "subs": {sid: (s.get("heading_pattern"), s.get("semantic_target"), s.get("move_out")) for sid, s in _subs(structure).items()}}
    return hashlib.sha256(json.dumps(keys, sort_keys=True, default=str).encode()).hexdigest()[:16]


def make_mapping(project, replan: bool = False, apply_semantic: bool = False) -> dict:
    path = project.path("proposal", "mapping.json")
    structure = _structure(project)
    if path.exists() and not (replan or apply_semantic):
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("routing_sig") in (None, _routing_sig(structure)):
            return old
        print("  (routing in proposal_structure.json changed: placing the requirements again; "
              "edits made by hand in mapping.json are replaced)")
    reqs = _load_requirements(project)
    m = build_mapping(reqs, structure)
    m["routing_sig"] = _routing_sig(structure)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        semantic_fallback(project, m, reqs, structure, apply=apply_semantic)
    except Exception as e:                       # model missing etc.: requirements simply stay unplaced
        print(f"  (semantic fallback skipped: {str(e)[:100]})")
    path.write_text(json.dumps(m, indent=1, ensure_ascii=False), encoding="utf-8")
    return m


class _Bm25:
    """rank_bm25 when installed (it is in requirements.txt); a small stand-in otherwise."""
    def __init__(self, docs: list[list[str]]):
        try:
            from rank_bm25 import BM25Okapi
            self._m = BM25Okapi(docs)
        except ImportError:
            self._m, self._docs = None, docs
            n = len(docs)
            df = Counter(t for d in docs for t in set(d))
            self._idf = {t: math.log(1 + (n - c + .5) / (c + .5)) for t, c in df.items()}
            self._avg = sum(map(len, docs)) / max(n, 1)

    def scores(self, q: list[str]) -> list[float]:
        if self._m is not None:
            return list(self._m.get_scores(q))
        out = []
        for d in self._docs:
            tf, s = Counter(d), 0.0
            for t in set(q):
                if t in tf:
                    s += self._idf[t] * tf[t] * 2.5 / (tf[t] + 1.5 * (0.25 + .75 * len(d) / self._avg))
            out.append(s)
        return out


class KBIndex:
    """Hybrid retrieval (BGE-M3 dense + BM25, fused with RRF) over the approved KB text."""
    def __init__(self, blocks: list[dict], dense: bool = True):
        from rfp_sys.pipeline.index import tokenize
        self.tokenize = tokenize
        self.chunks = [{"cid": f"{b['id']}.{n}", "block": b["id"], "sub": b["target"], "text": t}
                       for b in blocks if b["target"] for n, t in enumerate(kb.block_chunks(b), 1)]
        self.bm25 = _Bm25([tokenize(c["text"]) for c in self.chunks]) if self.chunks else None
        self.vecs = None
        if dense and self.chunks:
            try:
                self.vecs = _encode([c["text"] for c in self.chunks])
            except Exception as e:                      # model missing: BM25 only, say so
                print(f"  (KB dense search off, BM25 only: {str(e)[:80]})")

    def search(self, query: str, sub: str, k: int = 3) -> list[dict]:
        from rfp_sys.pipeline.retrieval import rrf_fuse
        idx = [i for i, c in enumerate(self.chunks) if c["sub"] == sub]
        if not idx:
            return []
        sc = self.bm25.scores(self.tokenize(query))
        sparse = [self.chunks[i]["cid"] for i in sorted(idx, key=lambda i: -sc[i]) if sc[i] > 0][:30]
        dense = []
        if self.vecs is not None:
            q = _encode([query])[0]
            dense = [self.chunks[i]["cid"] for i in sorted(idx, key=lambda i: -float(self.vecs[i] @ q))][:30]
        fused = rrf_fuse({"dense": dense, "bm25": sparse}, k=SETTINGS.retrieval.rrf_k)
        by = {c["cid"]: c for c in self.chunks}
        return [by[c] for c, _ in sorted(fused.items(), key=lambda kv: -kv[1]["score"])[:k]]


COVER_SCHEMA = {"type": "object", "properties": {"decisions": {"type": "array", "items": {
    "type": "object", "properties": {
        "requirement_id": {"type": "string"},
        "status": {"type": "string", "enum": ["covered", "partial", "not_covered"]},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "gap": {"type": "string"}},
    "required": ["requirement_id", "status", "evidence", "gap"]}}}, "required": ["decisions"]}

COVER_SYSTEM = ("You check whether a vendor's approved proposal text already answers tender "
                "requirements. You answer with JSON only.")
COVER_PROMPT = """Proposal subsection: {title}

Approved SCS text (the ONLY thing you may rely on; numbered):
{kb}

Requirements:
{reqs}

For EACH requirement decide whether the approved text already answers it:
- "covered": the text clearly addresses what the requirement asks (same subject and substance).
- "partial": the text addresses only part of it; say in "gap" what is missing.
- "not_covered": the text does not address it.
Judge only from the approved text, never from general knowledge. In "evidence" list the ids \
(K1, K2 ...) of the passages you relied on (empty if not_covered). Be strict: a passage that \
merely mentions the same general topic is not "covered".
Return {{"decisions": [{{"requirement_id": "...", "status": "...", "evidence": [], "gap": ""}}]}} \
with exactly one entry per requirement."""
STOP = set("the a an and or of to in for with on by be is are shall must should will that this "
           "all any as from at it its their his her system solution vendor bidder".split())


def _content_words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{4,}", s.lower()) if w not in STOP}


def _guard_cover(d: dict, req: dict, kb_by_id: dict[str, dict]) -> dict:
    status = d.get("status", "not_covered")
    ev = [e for e in d.get("evidence", []) if e in kb_by_id]
    note = ""
    if status in ("covered", "partial") and not ev:
        status, note = "not_covered", "no valid evidence cited"
    if status == "covered":
        words, have = _content_words(req["text"]), _content_words(" ".join(kb_by_id[e]["text"] for e in ev))
        if words and len(words & have) / len(words) < 0.2:
            status, note = "partial", "weak wording overlap with the cited text"
    return {"status": status, "evidence": ev, "gap": (d.get("gap") or "").strip(), "note": note}


def check_coverage(sub: dict, reqs: list[dict], kbi: KBIndex) -> dict[str, dict]:
    out: dict[str, dict] = {}
    small = [reqs[i:i + 6] for i in range(0, len(reqs), 6)]          # judge 6 at a time, none skipped
    jobs = []
    for batch in small:
        picked, seen = [], set()
        for r in batch:
            for c in kbi.search(r["text"], sub["id"], 3):
                if c["cid"] not in seen:
                    seen.add(c["cid"])
                    picked.append(c)
        picked = picked[:8]
        if not picked:
            out.update({r["id"]: {"status": "not_covered", "evidence": [], "gap": "", "note": "no KB text"}
                        for r in batch})
            continue
        ids = {f"K{n}": {**c, "kid": f"K{n}"} for n, c in enumerate(picked, 1)}
        prompt = COVER_PROMPT.format(
            title=f"{sub['id']} {sub['title']}",
            kb="\n\n".join(f"[{k}] {v['text'][:900]}" for k, v in ids.items()),
            reqs="\n".join(f"- {r['id']}: {r['text'][:500]}" for r in batch))
        jobs.append((batch, ids, prompt))

    def judge(job):
        return llm.chat_json([{"role": "system", "content": COVER_SYSTEM},
                              {"role": "user", "content": job[2]}], COVER_SCHEMA, num_predict=1500)

    n = min(_workers(), len(jobs))
    if n > 1:
        with ThreadPoolExecutor(n) as ex:
            results = list(ex.map(judge, jobs))
    else:
        results = [judge(j) for j in jobs]
    for (batch, ids, _p), data in zip(jobs, results):
        got = {x.get("requirement_id"): x for x in data.get("decisions", [])}
        for r in batch:
            g = _guard_cover(got[r["id"]], r, ids) if r["id"] in got else \
                {"status": "not_covered", "evidence": [], "gap": "", "note": "judge skipped it"}
            g["evidence_blocks"] = sorted({ids[e]["block"] for e in g["evidence"]})
            out[r["id"]] = g
    return out


PARA_SCHEMA = {"type": "object", "properties": {
    "paragraphs": {"type": "array", "items": {"type": "object", "properties": {
        "text": {"type": "string"},
        "kind": {"type": "string", "enum": ["body", "list"]},
        "module": {"type": "string"},
        "requirement_ids": {"type": "array", "items": {"type": "string"}}},
        "required": ["text", "kind", "module", "requirement_ids"]}},
    "vendor_inputs": {"type": "array", "items": {"type": "string"}}},
    "required": ["paragraphs", "vendor_inputs"]}

WRITE_SYSTEM = ("You are a senior solution architect and proposal writer at {vendor_full} writing part of "
                "the technical proposal that {vendor} submits to {client}. You write specific, "
                "implementation-level prose that could only belong to THIS tender. You answer with JSON only.")

# House style of SCS's approved proposals: formal third-person future tense, built from the tender's own facts.
VOICE = """Voice and style (follow the approved SCS proposals):
- Formal, confident prose in the future tense. Refer to the vendor as "{vendor_full}" the first time in \
this subsection. Do not name the vendor in every sentence or paragraph. Name it ("{vendor}" or \
"{vendor_alt}") only where the sentence is about the vendor's own commitment or delivery work (for example \
"{vendor} will migrate ..."); at most once or twice per subsection. Everywhere else use the system, module, \
platform, function, "the solution", "the delivery team", a passive form ("Data will be encrypted ...") or a \
plain statement of what happens ("Each document will be searchable within ..."). Describe what the system \
does, stores, shows, blocks or exports with the system, module or function as the subject. Never write "the Vendor", "the Bidder" or "the Contractor", and never use "I".
- Be specific to this tender. Use the RFP's own names for the client, its departments and units, systems \
it must integrate with, laws, rules and standards, sites, languages, user groups and report types. A \
sentence that would fit any tender ("a robust, scalable, user-friendly solution") is not acceptable.
- Say how, not only what: the component or module, who uses it, what it does with the data, which \
control or standard applies, which system it connects to.
- No marketing superlatives, no filler, no repeated opening words in consecutive paragraphs. Do not \
mention requirement ids, page numbers or the word "RFP" more than needed (say "the RFP" at most once or \
twice per subsection, preferably "{client} requires").
- End a paragraph on its last fact. Do not close with a sentence that begins "This will ensure / enable / \
allow / help", and do not add result clauses ("ensuring accuracy", "improving efficiency", "for timely \
resolution") unless the excerpts state that result.
- Do not use bullet characters, numbering, markdown or headings inside "text"."""

FACTS = """Facts (strict):
- Numbers, dates, durations, percentages, reference numbers and names may only come from the \
requirements, the RFP excerpts or the approved text. If a value is needed but not given (uptime, RTO/RPO, \
response time, users, retention, frequency ...), write [VENDOR TO CONFIRM: proposed <parameter>]. If a \
fact such as a reference number is simply not in the excerpts, leave it out.
- Never state anything about {vendor} itself that is not in the approved text: experience, past \
projects, clients, certifications, team size or members, product or tool names, partnerships, years in \
business. If the subsection needs such a fact write [VENDOR TO CONFIRM: <what SCS must provide>].
- Write an abbreviation exactly as the RFP writes it. Give its long form only if the excerpts give that long \
form; never work out or guess what an abbreviation stands for.
- Do not name commercial products, brands or cloud vendors unless the RFP itself names them.
- Do not add features the RFP does not ask for.
- Use the RFP's own words for the delivery and hosting model and never rename it. Do not contradict the \
hosting constraints."""

LIST_RULE = """- When the RFP lists parallel capabilities (channels, report types, integrations, user actions), you \
may write ONE short lead-in sentence ending with a colon (kind "body") followed by one item per capability \
(kind "list"), each item a single complete sentence. At most one list per answer; everything else is kind \
"body"."""

STYLES = {
    "default": """Structure:
- Group related requirements and write 1 to 3 paragraphs for each group, each of 4 to 7 sentences \
(about 70 to 130 words). Do not write one paragraph per requirement and do not just restate a \
requirement; describe how it is met.
- Do not end every paragraph with a testing or acceptance sentence.
""" + LIST_RULE,
    "modules": """Structure (this subsection is written module by module):
- Set "module" on EVERY paragraph to the name of the functional module the paragraph belongs to, as the \
RFP names it. Use exactly the same name for all \
paragraphs of one module, and reuse a name from "Modules already written".
- Under each module: one short overview paragraph (2 to 3 sentences: what the module provides and who uses it), \
then paragraphs for its capabilities. Begin each module's first paragraph with the module's full name (never with 'It' or 'This'). {length}Keep it concise: group 3 to 4 related requirements into ONE paragraph of \
4 to 6 sentences (about 80 to 120 words) that names the concrete capabilities. Never write one paragraph per \
requirement, state every capability ONCE in the whole subsection (never again under another module), never turn a \
sub-feature (reports, dashboards, device management, user management and the like) into a module or a heading: \
describe it inside the paragraphs of its module, and do not add generic benefit, testing or acceptance sentences \
or ", ensuring ..." / ", enabling ..." result clauses. Write ONLY about the requirements listed in this batch; do not \
summarise the whole module again and do not draw on RFP excerpts about other requirements. A batch with 1 or 2 \
requirements gets one paragraph. Cover every requirement id listed.
- {intro}
""" + LIST_RULE,
}

INTRO_FIRST = ('The very first paragraph of this subsection (kind "body", module "", no requirement ids) is one sentence '
               'saying that {vendor_full} will develop the modules described below and, if the RFP names a delivery model, '
               'deliver them under it (use the RFP\'s own words for it; leave that part out if the RFP names none). It ends '
               'with a full stop and does not name the modules.')
INTRO_LATER = 'Do not write an introduction for the modules; start with the module of this batch.'

WRITE_PROMPT = """Proposal subsection: {title}
Purpose of this subsection: {purpose}
{instruction}

Approved {vendor} text that is ALREADY in this subsection (do not repeat, rephrase or contradict \
it; write only what it does not say):
{kb}

Requirements still to answer (a "gap" says what the approved text leaves out):
{requirements}

RFP excerpts (the tender's own text; use them for scope, terminology and numbers):
{rfp}

RFP deployment and hosting constraints (never contradict them):
{context}
{modules_so_far}
Write the missing text. List in "requirement_ids" every requirement a paragraph answers; every \
requirement id above must appear in at least one paragraph. Set "kind" to "body" unless the paragraph is \
a list item. Set "module" as instructed below (otherwise "").

""" + VOICE + """

{style}

""" + FACTS + """
- "vendor_inputs": short phrases for what {vendor} must supply (empty list if nothing).

Return {{"paragraphs": [{{"text": "...", "kind": "body", "module": "", "requirement_ids": ["REQ-001"]}}], "vendor_inputs": []}}"""

NARR_PROMPT = """Proposal subsection: {title}
Purpose of this subsection: {purpose}
{instruction}

This is a narrative subsection. Cover these points in this order, one paragraph per point. If the RFP \
gives no material for a point, skip that point rather than padding it:
{outline}

Approved {vendor} text already in this subsection (do not repeat it):
{kb}

Requirements mapped here (each must be reflected in at least one paragraph; give its id in "requirement_ids"):
{requirements}

RFP excerpts (your ONLY source of facts about the client and the project):
{rfp}

Capabilities the RFP asks for, by module (titles only; use them to name what each stakeholder group needs):
{digest}

RFP deployment and hosting constraints (never contradict them):
{context}

Write the subsection. Every paragraph is "kind": "body" and "module": "". Each paragraph has 4 to 7 \
sentences (about 80 to 140 words) of flowing prose; use no lists.

""" + VOICE + """
- Write about the client in the third person: its full official name from the RFP once, then "{client}".
- Ground EVERY sentence in the excerpts above. Do not describe the client's mandate, programmes, functions, \
departments or users from general knowledge. If the excerpts name its departments, wings, sections, \
systems, laws, policies, rules, SOPs, sites, languages or channels, use those exact names; if they do not say \
something, say less. A short accurate paragraph is better than a long generic one. Never write generic \
filler such as "data management, customer service, transaction processing and compliance monitoring" \
unless the excerpts say exactly that.

""" + FACTS + """
- "vendor_inputs": short phrases for what {vendor} must supply (empty list if nothing).

Return {{"paragraphs": [{{"text": "...", "kind": "body", "module": "", "requirement_ids": []}}], "vendor_inputs": []}}"""


def remove_claims(text: str, allowed: str) -> tuple[str, list[str]]:
    allowed_l, flags, out = allowed.lower(), [], []
    for s in G.SENT_RE.split(text.strip()):
        if G.PH in s:
            out.append(s)
            continue
        hit = next((m.group(0) for p in CLAIM_PATTERNS
                    if (m := p.search(s)) and
                    not re.search(r"(?<![a-z0-9])" + re.escape(m.group(0).lower()) + r"(?![a-z0-9])", allowed_l)),
                   None)
        if hit:
            flags.append(f"claim_removed: {hit}")
            if not any(G.REMOVED_MARK in o for o in out):
                out.append(f"[VENDOR TO CONFIRM: {G.REMOVED_MARK}]")
        else:
            out.append(s)
    return " ".join(out), flags


def _drop_sentences(text: str, bad) -> tuple[str, int]:
    """Remove the sentences for which bad(sentence) is true; a sentence holding a [VENDOR TO CONFIRM] is kept."""
    keep, n = [], 0
    for s in G.SENT_RE.split(text.strip()):
        if s and G.PH not in s and bad(s):
            n += 1
        elif s:
            keep.append(s)
    return " ".join(keep).strip(), n


def _strip_placeholders(text: str) -> str:
    """Subsections marked "no_placeholders" in proposal_structure.json: drop every sentence that holds a
    [VENDOR TO CONFIRM], so the text states only what the RFP and SCS's own approved facts support."""
    keep = [s for s in G.SENT_RE.split(text.strip()) if s and not VENDOR_RE.search(s)]
    return " ".join(keep).strip()


_UNGROUNDED_TECH = re.compile(
    r"\b(docker|kubernetes|kafka|redis|rabbitmq|elasticsearch|postgre(?:s|sql)|mysql|oracle|mongodb|nginx|jenkins|"
    r"terraform|ansible|prometheus|grafana|kibana|tensorflow|pytorch|openshift|hadoop|checksum|cryptographic hash\w*|"
    r"active-active|cloud-edge|edge computing|gpu-accelerated)\b", re.I)


def clean_unsupported(text: str, allowed: str, evidence: str, ground: bool) -> tuple[str, list[str]]:
    """Take out what the RFP and the approved text do not support, instead of leaving it for a reviewer:
    1) sentences with a number that is in neither the requirement nor the evidence,
    2) sentences naming a tool or product that is in neither,
    3) narrative sentences whose wording is mostly absent from the RFP excerpts (general knowledge).
    The reader never sees a 'review' line for these: the sentence is simply not in the proposal. Counts are kept
    in the paragraph flags (hidden on the page, counted in proposal/report.json)."""
    al = allowed.lower()
    note: list[str] = []
    text, n = _drop_sentences(text, lambda s: bool(G.unsupported_numbers(s, allowed)))
    if n:
        note.append(f"auto_removed: {n} sentence(s) with numbers not in the RFP")
    text, n = _drop_sentences(text, lambda s: any(m.group(0).lower() not in al for m in _UNGROUNDED_TECH.finditer(s)))
    if n:
        note.append(f"auto_removed: {n} sentence(s) naming tools not in the RFP")
    if ground:
        have = _content_words(evidence)
        text, n = _drop_sentences(text, lambda s: len(_content_words(s)) >= 6 and
                                  len(_content_words(s) & have) / len(_content_words(s)) < 0.4)
        if n:
            note.append(f"auto_removed: {n} sentence(s) not supported by the RFP excerpts")
    return text, note


def guard_paragraph(par: dict, by_id: dict[str, dict], title: str, extra: str, ground: bool = False,
                    checks: list[dict] | None = None, sub: dict | None = None) -> dict:
    kind = par.get("kind") if par.get("kind") in ("body", "list") else "body"
    ids = [i for i in par.get("requirement_ids", []) if i in by_id]
    req_text = " ".join(by_id[i]["text"] for i in ids)
    allowed = " ".join([req_text, title, extra])
    text = G.normalize_placeholders((par.get("text") or "").strip())
    text, flags = remove_claims(text, allowed)
    text, cleaned = clean_unsupported(text, allowed, extra, ground)
    flags += cleaned
    if sub:                                                 # structure keys: strip_marketing, require_grounding, strip_result_clauses
        if sub.get("strip_marketing"):
            text = _strip_marketing(text, "" if sub["strip_marketing"] == "always" else allowed)
        if sub.get("require_grounding"):
            text, n_ung = _drop_ungrounded(text, sub["require_grounding"], allowed)
            if n_ung:
                flags.append(f"ungrounded_term: dropped {n_ung} sentence(s) naming something neither the RFP nor SCS's approved text states")
        if sub.get("strip_result_clauses"):
            text = _strip_result_clauses(text, "" if sub["strip_result_clauses"] == "always" else allowed)
    for chk in checks or []:                                # "drop": true in a check removes the matching sentences
        if chk.get("drop"):
            pat = re.compile(chk["pattern"], re.I)
            unl = re.compile(chk["unless"], re.I) if chk.get("unless") else None
            text, n = _drop_sentences(text, lambda x: bool(pat.search(x)) and not (unl and unl.search(x)))
            if n:
                flags.append(f"{chk['name']}: dropped {n} sentence(s)")
    if not text and ids and not (sub and sub.get("no_empty_placeholder")):   # everything was unsupported: say what SCS must supply
        text = f"[VENDOR TO CONFIRM: SCS to describe how {by_id[ids[0]]['title'][:80]} will be met]"
    if G.VAGUE_RE.search(text):
        flags.append("vague_rfp_reference")
    text, added = G.add_parameter_placeholders(text, req_text, extra)
    if added:
        flags.append("parameter_placeholder_added: " + ", ".join(added))
    if (re.search(r"\bcloud\b", text, re.I) and "cloud" not in allowed.lower()
            and re.search(r"data[- ]?cent|on-?prem|sovereignty", allowed, re.I)):
        flags.append("hosting_conflict: mentions cloud, RFP requires deployment in the client's data centres")
    flags += check_sentences(text, checks)
    if len(text) < (25 if kind == "list" else 40):
        flags.append("too_short")
    refs = "; ".join(dict.fromkeys(_ref(by_id[i]) for i in ids))
    return {"text": text, "kind": kind, "module": (par.get("module") or "").strip(),
            "requirement_ids": ids, "refs": refs, "flags": flags}


NARR_HEADINGS = (r"background|introduction|overview|objectives?|purpose|about|vision|mission|scope|"
                 r"project description|terms of reference|statement of work|stakeholders?|current (?:state|situation)|"
                 r"problem|deliverables|functional")
NARR_EXCLUDE = (r"^(?:instructions? to (?:bidders|vendors)|bid data sheet|procurement forms|table of contents|annexure\b)"
                r"|format of financial proposal|general terms and conditions|general conditions|special conditions"
                r"|past experience|historical contract|financial (?:data|documents|situation|capacity)"
                r"|average annual turnover|performance guarantee|bid security"
                r"|integrity pact|contract form|standard bidding|procurement notice|declaration")


def _scale() -> float:
    """Prompt budgets grow with the model's context window (LLM_NUM_CTX, default 8192)."""
    return max(1.0, min(1.5, SETTINGS.llm.num_ctx / 8192))


def exact_facts(sources, specs: list[dict] | None) -> list[str]:
    """Sentences copied from the RFP for facts that must be stated exactly (reference number, funding year,
    hosting and so on). Each spec in proposal_structure.json is {"pattern": regex} (first RFP sentence that
    matches) or {"text": "fixed sentence"}. Nothing is invented: a pattern that matches nothing gives nothing."""
    out: list[str] = []
    rfp = next((s for s in sources if s.kind == "rfp"), None)
    chunks = getattr(getattr(rfp, "_r", None), "chunks", None) or {}
    for spec in specs or []:
        if spec.get("text"):
            out.append(spec["text"].strip())
            continue
        pat = re.compile(spec["pattern"], re.I)
        for c in chunks.values():
            flat = " ".join((c.get("text") or "").split())
            hit = next((x for x in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"“•])", flat) if pat.search(x)), None)
            if hit:
                hit = hit.strip()
                if len(hit) > 320:                          # keep the part around the match, not the start
                    m = pat.search(hit)
                    hit = hit[max(0, m.start() - 140): m.end() + 140].strip()
                out.append(hit)
                break
    return list(dict.fromkeys(out))


def check_sentences(text: str, checks: list[dict] | None) -> list[str]:
    """Flags from proposal_structure.json "checks": {"name", "pattern", optional "unless"}. A sentence that
    matches pattern (and not unless) is flagged, so a person reviews it; nothing is rewritten."""
    flags: list[str] = []
    for chk in checks or []:
        pat = re.compile(chk["pattern"], re.I)
        unl = re.compile(chk["unless"], re.I) if chk.get("unless") else None
        for sent in G.SENT_RE.split(text.strip()):
            if pat.search(sent) and not (unl and unl.search(sent)):
                flags.append(f"{chk['name']}: {sent.strip()[:90]}")
    return flags


def narrative_evidence(sources, queries: list[str], heading_pattern: str | None = None,
                       max_chars: int = 7500, per_chunk: int = 1400, per_query: int = 3,
                       exclude: str | None = None) -> list[dict]:
    """Broad RFP context for a narrative subsection (1.1, 1.2): first the RFP's own background / scope
    sections, read in document order (so the specific names and facts are not missed), then several
    retrieval queries for what is still missing."""
    max_chars = int(max_chars * _scale())
    out, seen, used, n = [], set(), 0, 0

    def add(ev: dict, cap: int) -> None:
        nonlocal used, n
        if ev["chunk_id"] in seen or used >= cap:
            return
        seen.add(ev["chunk_id"])
        n += 1
        text = ev["text"][:per_chunk]
        out.append({**ev, "id": f"R{n}", "text": text})
        used += len(text)

    rfp = next((s for s in sources if s.kind == "rfp"), None)
    if rfp is None:
        return out
    chunks = getattr(getattr(rfp, "_r", None), "chunks", None)
    if chunks:
        hp = re.compile(heading_pattern or NARR_HEADINGS, re.I)
        ex = re.compile(NARR_EXCLUDE + (("|" + exclude) if exclude else ""), re.I)
        for c in chunks.values():
            path = " > ".join(c.get("section_path") or [])
            if hp.search(path + " " + (c.get("heading") or "")) and not ex.search(path) \
                    and c.get("chunk_type") != "table":
                add(rfp._ev(c), int(max_chars * 0.7))
    for q in queries:
        for ev in rfp.retrieve(q, per_query):
            if not ex.search(" > ".join(rfp._r.chunks[ev["chunk_id"]].get("section_path") or [])) if chunks else True:
                add(ev, max_chars)
    return out


def _rfp_stack(sub: dict, sources: list) -> dict:
    """SCS's default technology for a layer is replaced when the RFP names a different one for that layer."""
    layers = sub.get("rfp_stack")
    if not layers:
        return sub
    rfp = next((s for s in sources if s.kind == "rfp"), None)
    chunks = getattr(getattr(rfp, "_r", None), "chunks", None) or {}
    text = "\n".join(c.get("text") or "" for c in chunks.values())
    text = re.sub(r"\([^()]*,[^()]{0,600}[()]", " ", text)     # "UI tech (React, Angular, Vue)" lists skills, it sets no stack
    facts = list(sub.get("vendor_facts") or [])
    for layer, names in layers.items():
        found = [n for n in names if re.search(rf"(?<![\w.]){re.escape(n)}(?![\w])", text, re.I)]
        for i, f in enumerate(facts):
            if f.startswith(layer + ":") and any(n.lower() not in f.lower() for n in found):
                facts[i] = f"{layer}: {', '.join(found)}, as the RFP specifies"
    return {**sub, "vendor_facts": facts}


def module_key(path: list[str], idx: int, names: dict | None = None) -> str:
    """Module name from a requirement's section path: the path element at `idx`, without its leading number."""
    raw = path[idx] if len(path) > idx else (path[-1] if path else "")
    if len(path) > idx + 1 and _SCOPE_PATH_RE.search(raw):  # "Scope of Work" is not a module: its subsections are
        raw = path[idx + 1]
    name = re.sub(r"^\d+(?:\.\d+)*[.)]?\s*", "", raw).strip() or raw
    name = re.sub(r"^(?:SECTION\s+[IVXL]+[.:]?|[A-Z]\.)\s+", "", name).strip() or name     # "D. Software Requirements"
    for key, val in (names or {}).items():
        if name.lower().startswith(key.lower()):
            return val
    return name


def build_digest(reqs: dict, mapping: dict, sub_ids: list[str], idx: int, names: dict | None,
                 max_chars: int) -> str:
    """Requirement titles of other subsections, grouped by module: gives a narrative subsection (1.2) the
    concrete capabilities the RFP names, without sending 140 full requirements."""
    groups: dict[str, list[str]] = {}
    for sid in sub_ids:
        for rid in mapping["subsections"].get(sid, []):
            r = reqs.get(rid)
            if r:
                groups.setdefault(module_key(r["sources"][0]["section_path"], idx, names), []).append(r["title"])
    if not groups:
        return ""
    share = int(max_chars * _scale()) // len(groups)
    return "\n".join(f"{g}: {'; '.join(dict.fromkeys(t))[:share]}" for g, t in groups.items())


def _attach_ids(got: list[dict], batch: list[dict], by_id: dict) -> None:
    """A narrative paragraph rarely cites requirement ids: credit each requirement to the paragraph that
    shares the most wording with it, instead of re-running the whole narrative."""
    for r in batch:
        if any(r["id"] in g["requirement_ids"] for g in got):
            continue
        rw = _content_words(r["text"])
        best = max(got, key=lambda g: len(rw & _content_words(g["text"])) / max(len(rw), 1), default=None)
        if best and rw and len(rw & _content_words(best["text"])) / len(rw) >= 0.2:
            best["requirement_ids"].append(r["id"])
            best["refs"] = "; ".join(dict.fromkeys(_ref(by_id[i]) for i in best["requirement_ids"]))


def _module_headings(new: list[dict], state: dict) -> list[dict]:
    """modules style: put the module name on its own line whenever the module changes."""
    out = []
    for p in new:
        m = p.get("module", "")
        if m and m != state["last"]:
            out.append({"text": m, "kind": "heading", "module": m, "requirement_ids": [], "refs": "", "flags": []})
            state["last"] = m
            if m not in state["seen"]:
                state["seen"].append(m)
        out.append(p)
    return out


def _regroup(paras: list[dict], id_mod: dict | None = None) -> list[dict]:
    """modules style: keep all paragraphs of a module together (first-appearance order), headings re-inserted.
    A paragraph's module is the majority module of its requirement ids; one with no module and no ids is the
    introduction and goes first."""
    from collections import Counter
    body, order = [], []
    for p in paras:
        if p.get("kind") == "heading" and not p.get("requirement_ids"):
            continue
        m = (p.get("module") or "").strip()
        ids = list(dict.fromkeys(p.get("requirement_ids") or []))
        if id_mod and ids:
            c = Counter(id_mod[i] for i in ids if i in id_mod)
            if c:
                m = c.most_common(1)[0][0]
                p["module"] = m
        if ids != (p.get("requirement_ids") or []):
            p["requirement_ids"] = ids
        if p.get("refs"):
            p["refs"] = "; ".join(dict.fromkeys(x.strip() for x in p["refs"].split(";") if x.strip()))
        if m and m not in order:
            order.append(m)
        body.append((m, p))
    out, st = [], {"last": "", "seen": []}
    for m in [""] + order:
        out += _module_headings([p for mm, p in body if mm == m], st)
    return out


# ---------------------------------------------------------------- generation-time text control (p9)
def _rid_num(rid: str) -> int:
    return int(re.sub(r"\D", "", rid) or 0)


def _apply_move_out(out: dict, reqs: dict, structure: dict) -> None:
    """Per-subsection "move_out" rules ([{"pattern": regex, "to": "<subsection id>|commercial", "name": ...}]).
    A requirement the routing sent to a subsection but that belongs to another one (support text routed to the
    timeline, disaster recovery routed to the module specification ...) is moved BEFORE anything is written, so a
    subsection never has to write text of another one and then drop it."""
    moved: set[str] = set()
    for sid, sub in _subs(structure).items():
        rules = sub.get("move_out") or []
        for rid in list(out["subsections"].get(sid, [])) if rules else []:
            r = reqs.get(rid)
            if not r:
                continue
            for rule in rules:
                to = rule.get("to")
                if to == sid or not re.search(rule["pattern"], r["text"], re.I):
                    continue
                if to not in SPECIAL and to not in out["subsections"]:
                    continue
                out["subsections"][sid].remove(rid)
                if to in SPECIAL:
                    out[to].append(rid)
                    out["placements"].pop(rid, None)
                else:
                    out["subsections"][to].append(rid)
                    moved.add(to)
                    out["placements"][rid] = {"status": "placed", "source": "rule", "section": to,
                                              "rule": rule.get("name", "move_out")}
                out["reasons"][rid] = f"{rule.get('name', 'move_out')} ({sid} -> {to})"
                break
    for to in moved:
        out["subsections"][to].sort(key=_rid_num)


def assign_modules(need: list[dict], sub: dict) -> dict[str, str]:
    """{requirement id: module name} for a "modules" subsection that lists "module_roots".
    In some RFPs every module of the specification sits under ONE section path (here: Annexure "A"), so the module
    cannot be read from the path and the model used to invent a module per sub-feature. The requirements are walked in
    document order; a root starts at the first requirement matching its "start" pattern and the module only moves
    forward (a later mention of an earlier module does not switch back). Requirements matching "common_patterns"
    (the same capability repeated under every module) go to ONE common module and are written once."""
    roots = sub.get("module_roots") or []
    if not roots:
        return {}
    starts = [re.compile(x["start"], re.I) if x.get("start") else None for x in roots]
    common = [re.compile(c, re.I) for c in (sub.get("common_patterns") or [])]
    common_name = sub.get("common_name") or "Common Platform Capabilities"
    out: dict[str, str] = {}
    cur = 0
    for r in sorted(need, key=lambda r: (r["sources"][0]["page_start"], _rid_num(r["id"]))):
        probe = " ".join(str(r.get(k) or "") for k in ("title", "context", "text"))
        for j in range(cur + 1, len(roots)):
            if starts[j] and starts[j].search(probe):
                cur = j
                break
        out[r["id"]] = common_name if any(c.search(r["text"]) for c in common) else roots[cur]["name"]
    return out


_MARKETING_RE = re.compile(r"\b(?:robust|seamless(?:ly)?|comprehensive|state-of-the-art|cutting-edge|best-in-class|"
                           r"world-class|flagship|enterprise-grade)\s+", re.I)


def _strip_marketing(text: str, allowed: str) -> str:
    low = allowed.lower()
    out = _MARKETING_RE.sub(lambda m: m.group(0) if m.group(0).strip().lower() in low else "", text)
    return re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), out)


_RESULT_CLAUSE_RE = re.compile(r",?\s+(?:thereby\s+|thus\s+)?(ensuring|enabling|facilitating|improving|reducing|"
                               r"streamlining|promoting)\b[^.;:]*(?=[.;]|$)", re.I)
_RESULT_STEMS = {"ensuring": "ensur", "enabling": "enabl", "facilitating": "facilitat", "improving": "improv",
                 "reducing": "reduc", "streamlining": "streamlin", "promoting": "promot"}


def _strip_result_clauses(text: str, allowed: str) -> str:
    """Remove trailing ', ensuring ...' / ', enabling ...' result clauses the requirement text does not make itself
    (the model adds a benefit to almost every sentence). A clause is kept when the RFP uses the same verb."""
    low = allowed.lower()
    out = []
    for s in G.SENT_RE.split(text):
        for _ in range(2):
            m = _RESULT_CLAUSE_RE.search(s)
            if not m or _RESULT_STEMS[m.group(1).lower()] in low or len(s[:m.start()].split()) < 4:
                break
            s = s[:m.start()].rstrip(" ,") + s[m.end():]
        out.append(s)
    return " ".join(x for x in out if x and x.strip())


def _drop_ungrounded(text: str, patterns: list[str], allowed: str) -> tuple[str, int]:
    """require_grounding: a sentence that names a term matching one of these patterns is dropped unless that very
    term occurs in the RFP excerpts, the requirements or SCS's approved text (all in `allowed`). Stops the model
    from adding capabilities or products that only appear in the instruction's own examples."""
    rxs = [re.compile(p, re.I) for p in patterns]
    low = allowed.lower()
    keep, n = [], 0
    for s in G.SENT_RE.split(text):
        if s.strip() and "[VENDOR TO CONFIRM" not in s and any(
                m.group(0).lower() not in low for rx in rxs for m in rx.finditer(s)):
            n += 1
            continue
        keep.append(s)
    return " ".join(x for x in keep if x and x.strip()), n


def _cap_paragraphs(paras: list[dict], n: int) -> list[dict]:
    """max_paragraphs: keep the first n paragraphs; the requirement ids of the rest move to the last kept one."""
    body = [p for p in paras if p.get("kind") != "heading"]
    if len(body) <= n:
        return paras
    keep, over = body[:n], body[n:]
    last = keep[-1]
    for g_ in over:
        for i in g_.get("requirement_ids", []):
            if i not in last["requirement_ids"]:
                last["requirement_ids"].append(i)
        last["refs"] = "; ".join(dict.fromkeys(x.strip() for x in (last.get("refs", "") + ";" + g_.get("refs", "")).split(";") if x.strip()))
    ids = {id(p) for p in keep}
    return [p for p in paras if p.get("kind") == "heading" or id(p) in ids]


def _finish_paragraphs(paras: list[dict], sub: dict) -> list[dict]:
    """Last step of the writing itself: no sentence is said twice in the subsection, and the optional cap."""
    if sub.get("tidy_modules"):
        paras = _tidy_modules(paras, **(sub.get("dedupe") or {}))
    if sub.get("max_paragraphs"):
        paras = _cap_paragraphs(paras, int(sub["max_paragraphs"]))
    return paras


def _new_sig(sub: dict) -> str:
    keys = ("module_roots", "common_patterns", "common_name", "move_out", "dedupe", "strip_result_clauses",
            "strip_marketing", "require_grounding", "max_paragraphs", "no_empty_placeholder")
    return json.dumps({k: sub.get(k) for k in keys}, sort_keys=True, default=str)



def _drop_repeats(new: list[dict], earlier: list[dict], module: str, by_id: dict, first_batch: bool) -> list[dict]:
    """Modules style: the model sometimes writes the module overview again in every batch, or restates earlier
    paragraphs. Drop those (the requirement ids they carry move to a kept paragraph, so coverage is unchanged)."""
    prior = [_content_words(g["text"]) for g in earlier if g.get("module") == module and g["text"]]
    kept: list[dict] = []
    orphans: list[str] = []
    for k, g in enumerate(new):
        words = _content_words(g["text"])
        head = g["text"][:160].lower()
        overview = (not first_batch and k == 0 and "will be used by" in g["text"].lower()
                    and module.lower()[:25] in head)
        dup = G.PH not in g["text"] and any(words and w and len(words & w) / len(words | w) >= 0.5 for w in prior)
        if (overview or dup) and g["text"].strip():
            orphans += g.get("requirement_ids", [])
            continue
        kept.append(g)
        prior.append(words)
    if orphans:
        target = kept[-1] if kept else next((g for g in reversed(earlier) if g.get("module") == module
                                             and g.get("kind") != "heading"), None)
        if target is not None:
            for i in orphans:
                if i not in target["requirement_ids"] and i in by_id:
                    target["requirement_ids"].append(i)
                    target["refs"] = "; ".join(filter(None, [target.get("refs", ""), _ref(by_id[i])]))
        else:
            kept = new                                       # nothing to attach to: keep what was written
    return kept


_TEXT_KEY = re.compile(r'"text"\s*:\s*"')


_ESC = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", '"': '"', "\\": "\\", "/": "/"}


def partial_texts(raw: str) -> list[str]:
    """Texts of the "text" fields found so far in a JSON answer that is still being written (the last one may
    be cut off mid-word). Only the preview uses this; the saved paragraphs come from the finished JSON."""
    out, pos = [], 0
    while True:
        m = _TEXT_KEY.search(raw, pos)
        if not m:
            return out
        i, buf = m.end(), []
        while i < len(raw):
            c = raw[i]
            if c == '"':                                    # closing quote: this value is complete
                break
            if c == "\\":
                if i + 1 >= len(raw):
                    break                                   # escape cut off at the end of what we have
                e = raw[i + 1]
                if e == "u":
                    hx = raw[i + 2:i + 6]
                    if len(hx) < 4:
                        break
                    try:
                        buf.append(chr(int(hx, 16)))
                    except ValueError:
                        pass
                    i += 6
                    continue
                buf.append(_ESC.get(e, e))
                i += 2
                continue
            buf.append(c)
            i += 1
        out.append("".join(buf))
        if i >= len(raw):
            return out                                      # still inside this value
        pos = i + 1


def _preview_cb(emit, key: str, every: float = 0.15):
    """on_text callback for llm.chat_json: at most every `every` seconds, hand the paragraphs written so far to
    emit(key, text). "" (a new attempt starts) clears the preview."""
    st = {"t": 0.0}

    def cb(raw: str) -> None:
        if not raw:
            emit(key, None)
            st["t"] = 0.0
            return
        now = time.monotonic()
        if now - st["t"] < every:
            return
        st["t"] = now
        text = "\n\n".join(t for t in partial_texts(raw) if t)
        if text:
            emit(key, text)
    return cb


def write_gaps(sub: dict, structure: dict, need: list[dict], gaps: dict[str, str], kb_text: str,
               sources, ctx_items: list[dict], ctx_text: str,
               on_batch=None, digest: str = "", on_text=None) -> tuple[list[dict], list[str]]:
    names = {"vendor_name": structure["vendor_name"], "vendor": structure["vendor_short"],
             "vendor_full": structure.get("vendor_full") or structure["vendor_name"],
             "vendor_alt": structure.get("vendor_alt") or structure["vendor_short"],
             "client": structure["client_short"]}
    style = sub.get("style", "default")
    narrative = style == "narrative" and bool(sub.get("outline"))
    split = set(sub.get("module_split") or [])              # groups the model divides into capability modules itself
    mod_idx = sub.get("module_from_path")                   # modules style: module names from the RFP's section titles
    mod_map = sub.get("_mods")
    if mod_map is None and sub.get("module_roots"):
        mod_map = assign_modules(need, sub)                 # module per requirement from document order (see assign_modules)

    block = re.compile(sub["block_headings"], re.I) if sub.get("block_headings") else None
    common_nm = sub.get("common_name") or "Common Platform Capabilities"

    def mod_of(r: dict) -> str:
        if mod_map and r["id"] in mod_map:
            return mod_map[r["id"]]
        name = module_key(r["sources"][0]["section_path"], mod_idx, sub.get("module_names"))
        return common_nm if block and block.search(name) else name       # never a heading such as "General Provisions"
    if (mod_idx is not None and not mod_map and not sub.get("_group") and need
            and len({module_key(r["sources"][0]["section_path"], mod_idx, sub.get("module_names")) for r in need}) < 2):
        mod_idx = None             # the RFP's section titles do not separate the modules: let the model name them
    modular = mod_idx is not None or bool(mod_map)
    if sub.get("split_over") and need and modular:          # a group this large is divided into capability modules by theme
        _cnt = Counter(mod_of(r) for r in need)
        split |= {g for g, n_ in _cnt.items() if n_ > int(sub["split_over"])}
    batch_mod: list[str | None] = []
    if (style == "modules" and modular and need and not sub.get("_group")
            and _workers() > 1):
        # modules are independent: write each module in its own thread (its batches stay in order)
        groups: dict[str, list[dict]] = {}
        for r in need:
            groups.setdefault(mod_of(r), []).append(r)
        if len(groups) > 1:
            last = set(sub.get("module_last") or [])
            order = sorted(groups, key=lambda g: g in last)

            def one_module(item):
                i, g = item
                return write_gaps({**sub, "_group": g, "_intro": i == 0, "_mods": mod_map}, structure, groups[g], gaps, kb_text,
                                  sources, ctx_items, ctx_text, on_batch=on_batch, digest=digest, on_text=on_text)
            with ThreadPoolExecutor(min(_workers(), len(order))) as ex:
                parts = list(ex.map(one_module, enumerate(order)))
            paras = [x for ps, _ in parts for x in ps]
            paras = _finish_paragraphs(_regroup(paras), sub)
            if sub.get("_intro", True):
                paras = _lead_in(paras, names)
            ins = list(dict.fromkeys(i for _, ins_ in parts for i in ins_))
            return paras, ins
    if narrative:                                           # one call over the first requirements, the rest as usual
        batches = [need[:10]] + [c for b in (G._batches(need[10:]) if len(need) > 10 else []) for c in _split_batch(b)]
    elif sub.get("one_call") and need:          # one coherent text: batches would each write the whole section again
        batches = [need]
    elif style == "modules" and modular and need:
        groups: dict[str, list[dict]] = {}
        for r in need:
            groups.setdefault(mod_of(r), []).append(r)
        last = set(sub.get("module_last") or [])
        order = sorted(groups, key=lambda g: g in last)     # common-capabilities module goes last
        batches = []
        for g in order:
            bts = G._batches(groups[g])
            if len(bts) > 1 and len(bts[-1]) < 3:           # a tiny last batch makes the model pad with module-wide text
                tail = bts.pop()
                bts[-1] = bts[-1] + tail
            for bt in [c for b in bts for c in _split_batch(b)]:
                batches.append(bt)
                batch_mod.append(g)
    else:
        batches = [c for b in (G._batches(need) or [[]]) for c in _split_batch(b)] or [[]]   # [[]] = RFP context only
    facts = exact_facts(sources, sub.get("exact_facts")) if sources else []
    rules_txt = ""
    if sub.get("rules"):
        rules_txt += "\nRules for this subsection:\n" + "\n".join(f"- {r}" for r in sub["rules"])
    if facts:
        rules_txt += ("\nFacts to state exactly as the RFP words them (keep the names, numbers and meaning):\n"
                      + "\n".join(f"- {f}" for f in facts))
    if sub.get("vendor_facts"):
        rules_txt += ("\nSCS's own approved technology and practice (state these exactly; they may be named even though "
                      "the RFP does not name them):\n" + "\n".join(f"- {f}" for f in sub["vendor_facts"]))
    if sub.get("no_placeholders"):
        rules_txt += ("\nDo not write [VENDOR TO CONFIRM] anywhere in this subsection. If a detail is not stated by the "
                      "RFP or by SCS's approved facts above, leave it out; never name a product that is not listed.")
    cap_pm = int(sub.get("max_paragraphs_per_module") or 0)
    def cap_for(mod: str | None) -> int:
        """Paragraphs a module may have: the base cap, plus one more for every `reqs_per_paragraph` requirements
        (a module of 21 requirements cannot be told in 2 paragraphs), up to `max_paragraphs_hard`."""
        if not cap_pm or not mod:
            return cap_pm
        n_ = sum(1 for r in need if mod_of(r) == mod)
        per = max(1, int(sub.get("reqs_per_paragraph") or 6))
        return min(max(cap_pm, int(sub.get("max_paragraphs_hard") or 6)), max(cap_pm, -(-n_ // per)))

    def length_for(mod: str | None) -> str:
        c = cap_for(mod)
        return (f"Length: this module gets about {c} paragraphs in the whole subsection (one short overview, then dense capability "
                f"paragraphs that name every capability the requirements list); never more. " if c else "")
    _ASSIGN = ("Assign EVERY paragraph to one of the main systems or functional modules the RFP names (the top-level "
               "systems, portals or modules). NEVER create a module heading out of a sub-feature such as a user interface, "
               "design, record maintenance, data storage, reports, notifications or user management: describe it inside "
               "the paragraphs of the module it belongs to.")
    paragraphs, inputs = [], []
    mod_state = {"last": "", "seen": []}
    started: set[str] = set()
    bi = 0
    while bi < len(batches):
        bi += 1
        batch = batches[bi - 1]
        is_narr = narrative and bi == 1
        fixed_mod = batch_mod[bi - 1] if batch_mod else None
        if is_narr:
            evidence = narrative_evidence(sources, sub.get("queries") or [sub.get("query") or sub["title"]],
                                          sub.get("heading_pattern"),
                                          max_chars=sub.get("evidence_chars", 7500),
                                          exclude=sub.get("rfp_exclude")) if sources else []
        else:
            evidence = build_evidence(sources, sub.get("query") or sub["title"], batch) if sources else []
        reqs_txt = "\n".join(
            f"- {r['id']} [{r['priority']}]: {r['text'][:600]}"
            + (f"  (gap: {gaps[r['id']]})" if gaps.get(r["id"]) else "") for r in batch) \
            or "(none listed: write from the purpose and the RFP excerpts)"
        common = dict(
            title=f"{sub['id']} {sub['title']}", purpose=sub.get("purpose", sub["title"]),
            kb=kb_text[:2500] or "(none: this subsection has no approved text)",
            requirements=reqs_txt, rfp=G._fmt_evidence(evidence, "rfp"),
            context=ctx_text or "(none found)",
            instruction=(("Special instruction: " + sub["instruction"]) if sub.get("instruction") else "") + rules_txt,
            **names)

        def default_prompt(common_: dict) -> str:
            st = STYLES.get("modules" if style == "modules" else "default")
            intro = INTRO_FIRST if bi == 1 and not paragraphs and sub.get("_intro", True) else INTRO_LATER
            mods = ""
            if fixed_mod in split:
                mods = ("\nThese requirements are capabilities that apply across all modules. Group them by theme, one "
                        "capability module per theme, and set \"module\" on every paragraph to a short name for that "
                        "capability module, in the RFP's own wording for the capability. Give each capability module one "
                        "overview paragraph (what it provides and who uses it) and then its capabilities, "
                        + (f"about {cap_pm} paragraphs in all. " if cap_pm else "1 to 3 paragraphs in all. ")
                        + _ASSIGN + " Use exactly the same name for all paragraphs of one capability module"
                        + (". These modules are already written: " + "; ".join(mod_state["seen"]) + ". Do NOT re-introduce or "
                           "re-summarize them and write NO overview sentence for them: add only NEW capabilities from this batch "
                           "under the matching existing module name (exact name). Add a new module only if a requirement belongs "
                           "to none of them.\n" if mod_state["seen"] else ".\n"))
            elif fixed_mod:
                mods = (f'\nAll requirements in this batch belong to the module "{fixed_mod}". '
                        + ("Begin with one paragraph on what this module will provide and for whom, starting with the module's full name (never with 'It' or 'This'), then its capabilities.\n"
                           if fixed_mod not in started else
                           "The module has already been introduced: do not repeat its overview, continue with its capabilities.\n"))
                if sub.get("common_name") and fixed_mod == sub["common_name"]:
                    mods += ("These are capabilities that every module shares. Write each one ONCE, here, as the capability of the "
                             "platform as a whole; do not list them module by module and do not name the individual modules.\n")
                else:
                    mods += ("Write only what is specific to this module. Do not describe user and role management, audit logs, "
                             "password policy or other platform-wide capabilities here: they are written once under another heading. "
                             "Do not name a sub-feature as a module or a heading.\n")
                done = [g_["text"][:150] for g_ in paragraphs
                        if g_.get("module") == fixed_mod and g_.get("kind") != "heading" and g_.get("text")]
                if done:
                    mods += "Already written for this module (state none of it again): " + " | ".join(done[-6:]) + "\n"
            elif mod_state["seen"]:
                mods = ("\nModules already written (reuse these exact names): " + "; ".join(mod_state["seen"]) + "\n"
                        "Do NOT re-introduce or re-summarize them and write NO overview sentence for them: add only NEW "
                        "capabilities from this batch under the matching existing module name. " + _ASSIGN + "\n")
            elif style == "modules":
                mods = ("\n" + _ASSIGN + (f" Give each module about {cap_pm} paragraphs in all." if cap_pm else "") + "\n")
            return WRITE_PROMPT.format(
                style=st.format(intro=intro.format(**names), length=length_for(fixed_mod), **names) if "{intro}" in st else st,
                modules_so_far=mods, **common_)

        if is_narr:
            prompt = NARR_PROMPT.format(
                outline="\n".join(f"{n}. {t}" for n, t in enumerate(sub["outline"], 1)),
                digest=digest or "(none)", **common)
            tokens = 2600
        else:
            prompt = default_prompt(common)
            tokens = 3000
        tokens = min(tokens, GEN_MAX_TOKENS)
        by_id = {r["id"]: r for r in batch}
        extra = " ".join([e["text"] for e in evidence + ctx_items] + [kb_text] + facts + list(sub.get("vendor_facts") or [])
                         + [sub.get("grounding_text", "")])
        pv_key = f"{sub.get('_group') or ''}#{bi}"
        try:
            data = _chat_json_retry([{"role": "system", "content": WRITE_SYSTEM.format(**names)},
                                  {"role": "user", "content": prompt}], PARA_SCHEMA, num_predict=tokens,
                                 split_ok=not is_narr,
                                 on_text=_preview_cb(on_text, pv_key) if on_text else None)
        except Exception as e:
            if _is_too_big(e) and len(batch) > 1 and not is_narr:   # too much for one call: write it as two
                print(f"  ({sub['id']}: {len(batch)} requirements too long for one call, splitting)", flush=True)
                mid = (len(batch) + 1) // 2
                batches[bi - 1:bi] = [batch[:mid], batch[mid:]]
                if batch_mod:
                    batch_mod[bi - 1:bi] = [batch_mod[bi - 1]] * 2
                bi -= 1
                continue
            if not (_is_too_big(e) and not is_narr):
                raise
            data = _write_small([{"role": "system", "content": WRITE_SYSTEM.format(**names)},
                                 {"role": "user", "content": prompt}], batch)
        got = [guard_paragraph(p, by_id, sub["title"], extra, ground=is_narr, checks=sub.get("checks"), sub=sub) for p in data.get("paragraphs", [])]
        if is_narr:
            _attach_ids(got, batch, by_id)
        if sub.get("no_placeholders"):
            for g_ in got:
                g_["text"] = _strip_placeholders(g_["text"])
        missing = [r for r in batch if not any(r["id"] in g["requirement_ids"] for g in got)]
        if sub.get("one_call") and any(g["text"] for g in got):
            missing = []        # a second call would write the section again; uncited ids show in the validation report
        if missing:
            got2 = []
            step = len(missing) if is_narr else 4                # never re-run a long list in one call
            for k in range(0, len(missing), step):
                part = missing[k:k + step]
                reqs2 = "\n".join(f"- {r['id']} [{r['priority']}]: {r['text'][:600]}" for r in part)
                if is_narr:                                     # never re-run the whole narrative: write only the missing part
                    p2 = default_prompt({**common, "requirements": reqs2})
                else:
                    p2 = prompt.replace(reqs_txt, reqs2)
                msgs = [{"role": "system", "content": WRITE_SYSTEM.format(**names)}, {"role": "user", "content": p2}]
                try:
                    d2 = _chat_json_retry(msgs, PARA_SCHEMA, split_ok=not is_narr, num_predict=tokens)
                except Exception as e:
                    if not (_is_too_big(e) and not is_narr):
                        raise
                    d2 = _write_small(msgs, part)
                got2 += [guard_paragraph(p, by_id, sub["title"], extra, checks=sub.get("checks"), sub=sub) for p in d2.get("paragraphs", [])]
            if sub.get("no_placeholders"):
                for g_ in got2:
                    g_["text"] = _strip_placeholders(g_["text"])
            got += got2
        new = [g for g in got if g["text"]]
        if fixed_mod and fixed_mod not in split:            # the module name comes from the RFP, not from the model
            for k, g in enumerate(new):
                if not (bi == 1 and k == 0 and not g.get("module")):
                    g["module"] = fixed_mod
            started.add(fixed_mod)
        elif fixed_mod:                                     # split group: the model names the capability modules
            for k, g in enumerate(new):
                if not g.get("module") and not (bi == 1 and k == 0):
                    g["module"] = fixed_mod
                if block and block.search(g.get("module") or ""):
                    g["module"] = common_nm
            started.add(fixed_mod)
        if fixed_mod and fixed_mod not in split:
            new = _drop_repeats(new, paragraphs, fixed_mod, by_id, first_batch=not any(
                g_.get("module") == fixed_mod for g_ in paragraphs))
        cap = cap_for(fixed_mod) if fixed_mod else sub.get("max_paragraphs_per_module")   # optional cap; ids of dropped paragraphs move to the last kept one
        if cap and fixed_mod and fixed_mod not in split:
            have = sum(1 for g_ in paragraphs if g_.get("module") == fixed_mod and g_.get("kind") != "heading")
            room = max(0, cap - have)
            keep_, over = new[:room], new[room:]
            tgt = keep_[-1] if keep_ else next((g_ for g_ in reversed(paragraphs) if g_.get("module") == fixed_mod
                                                and g_.get("kind") != "heading"), None)
            if over and tgt is not None:
                for g_ in over:
                    _absorb(tgt, g_)
                new = keep_
        if style == "modules":
            if block:
                for g in new:
                    if block.search(g.get("module") or ""):
                        g["module"] = common_nm
            new = _module_headings(new, mod_state)
        paragraphs += new
        if on_batch:
            on_batch(new, bi, len(batches))
        if on_text:
            on_text(pv_key, None)                        # the final paragraphs replace the live preview
        if not sub.get("no_placeholders"):
            inputs += [x.strip() for x in data.get("vendor_inputs", []) if x.strip()]
        for g in got:
            for found in G.PH_RE.findall(g["text"]):
                if found.strip() and found.strip() not in inputs:
                    inputs.append(found.strip())
    if style == "modules" and batch_mod:
        paragraphs = _regroup(paragraphs, {r["id"]: batch_mod[k] for k, b in enumerate(batches) for r in b
                                           if batch_mod[k] not in split})
    if style == "modules" and cap_pm and (split or not modular):
        paragraphs = _cap_modules(paragraphs, cap_pm)       # modules the model named itself: about cap_pm paragraphs each
    paragraphs = _finish_paragraphs(paragraphs, sub)
    if style == "modules" and not sub.get("_group") and sub.get("_intro", True) and need:
        paragraphs = _lead_in(paragraphs, names)
    return paragraphs, list(dict.fromkeys(inputs))


def _chat_json_retry(messages, schema, tries: int = 3, split_ok: bool = False, **kw):
    """llm.chat_json, retried when the model returns malformed JSON (a long module batch sometimes does).
    split_ok: the caller can halve the batch, so ask once and let it split instead of asking for a longer answer."""
    if split_ok:
        return llm.chat_json(messages, schema, retry_bigger=False, **kw)
    last = None
    for _ in range(tries):
        try:
            return llm.chat_json(messages, schema, **kw)
        except Exception as e:          # malformed / truncated JSON: ask again
            last = e
            if "JSON" not in str(e) and "json" not in str(e).lower():
                raise
    raise last


def _write_small(messages, part: list[dict]) -> dict:
    """The smallest call (cannot be split). If it still does not fit in the tunnel's time limit, leave a marked gap
    for SCS instead of losing the whole subsection."""
    try:
        short = messages if part else messages[:-1] + [{**messages[-1], "content": messages[-1]["content"]
                 + "\n\nKeep the whole answer short: at most 5 paragraphs of 2 sentences each."}]
        return _chat_json_retry(short, PARA_SCHEMA, split_ok=True, num_predict=min(700, GEN_MAX_TOKENS))
    except Exception as e:
        if not _is_too_big(e):
            raise
    print(f"  (not written, marked [VENDOR TO CONFIRM]: {', '.join(r['id'] for r in part)})", flush=True)
    return {"vendor_inputs": [], "paragraphs": [
        {"text": f"[VENDOR TO CONFIRM: SCS to write the response for {r['id']}]", "kind": "body", "module": "",
         "requirement_ids": [r["id"]]} for r in part]}


def _inputs_hash(sub: dict, active: list[dict], blocks: list[dict], structure: dict | None = None) -> str:
    st = structure or {}
    h = hashlib.sha256(f"{PROMPT_VERSION}|{SETTINGS.llm.model}|{sub.get('purpose','')}|"
                       f"{sub.get('instruction','')}|{sub.get('style','')}|{sub.get('outline','')}|"
                       f"{sub.get('queries','')}|{sub.get('heading_pattern','')}|{sub.get('digest_from','')}|"
                       f"{sub.get('module_from_path','')}|{sub.get('module_names','')}|{sub.get('rules','')}|"
                       f"{sub.get('exact_facts','')}|{sub.get('checks','')}|{sub.get('rfp_exclude','')}|"
                       f"{sub.get('query','')}|{sub.get('needs_mention','')}|{sub.get('evidence_chars','')}|"
                       f"{sub.get('digest_chars','')}|{sub.get('module_last','')}|{sub.get('module_split','')}|{sub.get('max_paragraphs_per_module','')}|{sub.get('split_over','')}|{sub.get('reqs_per_paragraph','')}|{sub.get('max_paragraphs_hard','')}|{sub.get('block_headings','')}|{sub.get('keep_repeats','')}|"
                       f"{sub.get('write_when_empty','')}|{sub.get('context_only','')}|{sub.get('no_placeholders','')}|{sub.get('vendor_facts','')}|"
                       f"{st.get('client_short','')}|{st.get('vendor_name','')}|{st.get('vendor_short','')}|"
                       f"{st.get('vendor_full','')}|{_new_sig(sub)}|"
                       f"{sub.get('per_phase') or ''}{sub.get('quote_requirements') or ''}{'|one_call' if sub.get('one_call') else ''}"
                       f"{sub.get('strip_ungrounded') or ''}".encode())
    for r in active:
        h.update((r["id"] + r["text"]).encode())
    for b in blocks:
        h.update((b["hash"] + str(sorted(b.get("keep_rows") or []))).encode())
    return h.hexdigest()[:16]


def _writes_when_empty(sub: dict) -> bool:
    """A subsection with no requirement and no approved text is written from the RFP context only if its entry in
    proposal_structure.json asks for it (context_only, instruction, needs_mention or write_when_empty).
    Otherwise it is left empty (no LLM call, no filler text) and the document shows a [VENDOR TO CONFIRM] note."""
    if not SETTINGS.generate.skip_empty:
        return True
    return bool(sub.get("context_only") or sub.get("instruction") or sub.get("needs_mention")
                or sub.get("write_when_empty"))


# ---------------------------------------------------------------- repeats across subsections
def _earlier_sentences(project, sid: str, structure: dict) -> list[tuple[str, set]]:
    """Sentences already written in the subsections BEFORE this one (read from proposal/<id>.json)."""
    order = list(_subs(structure))
    out = []
    for other in order[:order.index(sid)] if sid in order else []:
        f = project.path("proposal", f"{other}.json")
        if not f.exists():
            continue
        try:
            paras = json.loads(f.read_text(encoding="utf-8")).get("paragraphs", [])
        except Exception:
            continue
        for par in paras:
            if par.get("kind") == "heading":
                continue
            for s in G.SENT_RE.split((par.get("text") or "").strip()):
                t = _tokens(s)
                if len(t) >= 6:
                    out.append((s, t))
    return out


def _drop_cross_repeats(project, sid: str, structure: dict, paragraphs: list[dict]) -> list[dict]:
    """Remove sentences that restate (token Jaccard >= REPEAT_MAX, or contained at REPEAT_MAX + 0.2) a sentence of an
    earlier subsection. A paragraph left empty is dropped, unless it answers a requirement: then it stays, flagged."""
    earlier = _earlier_sentences(project, sid, structure)
    if not earlier or not paragraphs:
        return paragraphs
    lim = SETTINGS.generate.repeat_max
    out = []
    for par in paragraphs:
        if par.get("kind") == "heading" or not par.get("text"):
            out.append(par)
            continue
        keep, dropped = [], 0
        for s in G.SENT_RE.split(par["text"].strip()):
            t = _tokens(s)
            rep = bool(t) and len(t) >= 6 and G.PH not in s and any(
                len(t & e) / len(t | e) >= lim or len(t & e) / min(len(t), len(e)) >= lim + 0.2 for _, e in earlier)
            if rep:
                dropped += 1
            else:
                keep.append(s)
        if not dropped:
            out.append(par)
        elif keep:
            out.append({**par, "text": " ".join(keep).strip(), "flags": list(par.get("flags", [])) +
                        [f"trimmed_repeats: {dropped} sentence(s) already stated in an earlier subsection"]})
        elif par.get("requirement_ids"):
            out.append({**par, "flags": list(par.get("flags", [])) + ["repeats_earlier_subsection"]})
    return out


class _Sink:
    """Progress events and terminal output of ONE subsection. While an earlier subsection is still being written
    they are held back; when this one becomes the next in order they are released and then stream live. This is
    what keeps the page and the terminal in order (1.1, 1.2, 1.3 ...) while the work runs in parallel."""
    def __init__(self, project):
        self.project, self.buf, self.live, self.lock = project, [], False, threading.Lock()
        self.sid, self.pv = None, {}                     # live preview: batch key -> text written so far

    def _do(self, kind, x) -> None:
        if kind == "e":
            _emit(self.project, x)
        else:
            print(x, flush=True)

    def event(self, e: dict) -> None:
        with self.lock:
            self.buf.append(("e", e)) if not self.live else self._do("e", e)

    def say(self, text: str) -> None:
        with self.lock:
            self.buf.append(("p", text)) if not self.live else self._do("p", text)

    def go_live(self) -> None:
        with self.lock:
            for kind, x in self.buf:
                self._do(kind, x)
            self.buf.clear()
            self.live = True
            self._flush_pv()

    # live preview: best effort, never breaks generation
    def preview(self, key: str, text: str | None) -> None:
        with self.lock:
            if text:
                self.pv[key] = text
            elif self.pv.pop(key, None) is None:
                return
            if self.live:
                self._flush_pv()

    def clear_preview(self) -> None:
        with self.lock:
            if self.pv:
                self.pv.clear()
                if self.live:
                    self._flush_pv()

    def _flush_pv(self) -> None:
        if self.sid is None:
            return
        try:
            f = self.project.path("proposal", "preview.json")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"sub": self.sid if self.pv else None, "ts": round(time.time(), 1),
                                     "items": [{"key": k, "text": t} for k, t in sorted(self.pv.items())]},
                                    ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


def compute_subsection(project, sub: dict, mapping: dict, reqs: dict, structure: dict, state: dict,
                       redo: bool, sink: _Sink) -> dict:
    """Phase 1 (safe to run in parallel): everything that needs the LLM. Writes nothing to disk."""
    sid = sub["id"]
    ids = mapping["subsections"].get(sid, [])
    active = [reqs[i] for i in ids if i in reqs]
    blocks = [b for b in state["included"]() if b["target"] == sid]
    path = project.path("proposal", f"{sid}.json")
    if sub.get("rfp_stack"):
        sub = _rfp_stack(sub, state["sources"]())
    h = _inputs_hash(sub, active, blocks, structure)
    if path.exists() and not redo and json.loads(path.read_text(encoding="utf-8")).get("inputs_hash") == h:
        return {"cached": True}

    sink.sid = sid
    sink.event({"type": "subsection_start", "sub": sid, "title": sub["title"],
                "requirements": len(active), "kb_blocks": len(blocks)})

    def on_batch(new: list[dict], k: int, n: int) -> None:
        sink.event({"type": "paragraphs", "sub": sid, "title": sub["title"],
                    "batch": k, "batches": n, "paragraphs": new})
        for p in new:
            sink.say(f"\n[{sid}] ({p['refs']})\n{p['text']}")

    decisions: dict[str, dict] = {}
    locked = sid in state.get("locked", ())
    if blocks and active and not locked:                  # a fixed section file is pasted as is: no coverage judging
        decisions = check_coverage(sub, active, state["kbi"]())
        sink.event({"type": "coverage", "sub": sid,
                    "counts": dict(Counter(d["status"] for d in decisions.values()))})
    need = [] if locked else [r for r in active if decisions.get(r["id"], {}).get("status") != "covered"]
    gaps = {i: d["gap"] for i, d in decisions.items() if d["status"] == "partial" and d["gap"]}

    paragraphs, inputs = [], []
    if sub.get("per_phase") and not locked:
        done = _write_phases(sub, structure, reqs, need, state, on_batch,
                             sink.preview if GEN_PREVIEW else None)
        if done:
            return {"cached": False, "h": h, "active": active, "blocks": blocks, "decisions": decisions,
                    "locked": locked, "paragraphs": done[0], "inputs": done[1], "from_context": not active,
                    "quoted": True}

    rows = [] if locked else _quoted_rows(sub.get("quote_requirements"), reqs)
    quoted_ids = {r["id"] for _, r in rows}
    need = [r for r in need if r["id"] not in quoted_ids]
    if rows:                    # the rows state the facts, so the model gets its own instruction for the text below them
        sub = {**sub, **sub["quote_requirements"].get("with_rows", {})}
    # written from the RFP context alone: no requirement is mapped here and either the subsection is
    # marked context_only (1.1, 1.2) or no approved text covers it
    from_context = (not locked) and (not active or (rows and not need)) and (sub.get("context_only") or not blocks) and _writes_when_empty(sub)
    nm = sub.get("needs_mention")
    if from_context and nm and not state["sources"]()[0].scan(nm["pattern"], 1):
        paragraphs = [{"text": nm["not_specified"], "requirement_ids": [], "refs": "", "flags": []}]
        inputs = [x.strip() for x in G.PH_RE.findall(nm["not_specified"])]   # RFP never mentions it: claim nothing
    elif need or from_context:
        paragraphs, inputs = write_gaps(
            sub, structure, need, gaps,
            "\n".join(t for b in blocks for t in kb.block_chunks(b))[:2500],
            state["sources"](), state["ctx_items"](), state["ctx_text"](), on_batch=on_batch,
            on_text=sink.preview if GEN_PREVIEW else None,
            digest=build_digest(reqs, mapping, sub["digest_from"], sub.get("module_from_path", 1),
                                sub.get("module_names"), sub.get("digest_chars", 3200))
            if sub.get("digest_from") else "")
    if rows:
        paragraphs = _quoted_paragraphs(sub["quote_requirements"], rows, structure["vendor_short"]) + paragraphs
    _drop_unneeded_markers(paragraphs, reqs)
    if sub.get("strip_ungrounded"):
        rfp = next((s for s in state["sources"]() if s.kind == "rfp"), None)
        chunks = getattr(getattr(rfp, "_r", None), "chunks", None) or {}
        _strip_ungrounded(paragraphs, sub["strip_ungrounded"], " ".join(c.get("text") or "" for c in chunks.values()))
    return {"cached": False, "h": h, "active": active, "blocks": blocks, "decisions": decisions, "locked": locked,
            "paragraphs": paragraphs, "inputs": inputs, "from_context": from_context,
            "quoted": bool(rows)}


def _quoted_rows(spec: dict | None, reqs: dict) -> list[dict]:
    """"quote_requirements": RFP requirements matching "pattern" (and not "exclude") that are copied word for word,
    so the model cannot change a month, a duration or a service level. Rows that start with the same label
    ("P1-M2: ... - ...") are written once, and a trailing payment percentage is cut off."""
    if not spec:
        return []
    found: dict[str, tuple[str, dict]] = {}
    for r in sorted(reqs.values(), key=lambda r: r["id"]):
        t = " ".join(r["text"].split())
        path = " > ".join((r.get("sources") or [{}])[0].get("section_path") or [])
        if not re.search(spec["pattern"], t, re.I) or (spec.get("exclude") and re.search(spec["exclude"], t, re.I)):
            continue
        if "|" in t or len(t) > 450 or (spec.get("exclude_path") and re.search(spec["exclude_path"], path, re.I)):
            continue                # flattened tables and bid-process sections are not milestones or service levels
        t = re.sub(r"(\bMonths?\s*\d{1,2})\s*[-–]\s*\d{1,3}\s*%.*$", r"\1", t, flags=re.I)   # payment share
        label = re.match(r"([A-Z]{1,3}\d?-[A-Z]?\d+)\b", t)
        key = label.group(1) if label else t.lower()
        if key not in found or len(t) > len(found[key][0]):
            found[key] = (t, r)
    return list(found.values())[:spec.get("max", 24)]


def _drop_unneeded_markers(paras: list[dict], reqs: dict) -> None:
    """The model sometimes adds "[VENDOR TO CONFIRM: proposed data retention period]" to a paragraph whose
    requirements never mention retention. Keep a "proposed <parameter>" marker only when a word of the
    parameter appears in the requirements the paragraph cites."""
    for p in paras:
        ids = p.get("requirement_ids") or []
        text = " ".join(" ".join((reqs.get(i) or {}).get("text", "").split()) for i in ids).lower()
        if not text or "[VENDOR TO CONFIRM" not in p["text"]:
            continue
        def fix(m):
            mk = m.group(0).strip()
            par = re.sub(r"^\[VENDOR TO CONFIRM:\s*proposed\s*", "", mk, flags=re.I).rstrip("]")
            words = [w[:5] for w in re.findall(r"[a-z]{4,}", par.lower()) if w not in ("data", "period", "value")]
            if mk.lower().startswith("[vendor to confirm: proposed") and words and not any(w in text for w in words):
                return ""
            return m.group(0)
        p["text"] = re.sub(r"\s*\[VENDOR TO CONFIRM[^\]]*\]", lambda m: fix(m), p["text"])


def _strip_ungrounded(paras: list[dict], patterns: list[str], rfp_text: str) -> None:
    """"strip_ungrounded": cuts a phrase (not the whole sentence) such as ", starting from contract signing" when
    the RFP never uses the term captured by group 1."""
    low = " ".join(rfp_text.split()).lower()
    for p in paras:
        for rx in patterns:
            p["text"] = re.sub(rx, lambda m: m.group(0) if m.group(1).lower() in low else "", p["text"], flags=re.I)


def _quoted_voice(text: str, vendor: str) -> str:
    """A copied RFP line reads as the vendor's commitment: "1. The vendor shall ensure" -> "SCS will ensure"."""
    text = re.sub(r"^\s*\d{1,2}[.)]\s*(?=[A-Z])", "", text)
    return re.sub(r"\bthe (?:vendor|bidder|successful bidder|selected (?:firm|vendor|bidder)|contractor|service provider) "
                  r"(?:shall|must|will)\b", lambda m: f"{vendor} will", text, flags=re.I)


def _quoted_paragraphs(spec: dict, rows: list, vendor: str) -> list[dict]:
    para = lambda text, ids, refs: {"text": text, "kind": "body", "module": "", "flags": [],
                                    "requirement_ids": ids, "refs": refs}
    return [para(spec["intro"], [], "")] + [para(_quoted_voice(t, vendor), [r["id"]], _ref(r)) for t, r in rows]


_PHASE_RE = re.compile(r"\bphase[\s\-–]*(\d{1,2}|IV|I{1,3}|V)\b|\bP(\d)-M\d", re.I)
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}
_NUMWORD = {w: str(i) for i, w in enumerate(("one", "two", "three", "four", "five", "six", "seven", "eight",
                                             "nine", "ten", "eleven", "twelve"), 1)}


def _phases_in(text: str) -> set[int]:
    return {_ROMAN.get(v.lower()) or int(v) for v in (a or b for a, b in _PHASE_RE.findall(text))}


def _phase_of(r: dict) -> int | None:
    """The one phase a requirement belongs to: named in its own text, else in its section titles."""
    if re.search(r"post[\s-]*go[\s-]*live|final go[\s-]*live", r["text"], re.I):
        return None                                     # support after the last phase belongs to no single phase
    lead = re.match(r"\W*(?:phase\s*(\d)\b|P(\d)-)", r["text"], re.I)
    if lead:                                            # "Phase 2: ... starts after Phase 1" is about Phase 2
        return int(lead.group(1) or lead.group(2))
    own = _phases_in(r["text"])
    if own:
        return own.pop() if len(own) == 1 else None
    under = _phases_in(" > ".join((r.get("sources") or [{}])[0].get("section_path") or []))
    return under.pop() if len(under) == 1 else None


def _times(text: str) -> set[str]:
    """Every month number and duration written in a text, to compare what the model wrote with what the RFP says."""
    t = re.sub(r"\b(" + "|".join(_NUMWORD) + r")\b", lambda m: _NUMWORD[m.group(1).lower()], text, flags=re.I)
    found = set()
    for m in re.finditer(r"\bmonths?\s*(\d{1,2})(?:\s*(?:-|–|to|and)\s*(\d{1,2}))?", t, re.I):
        found |= {"M" + x for x in m.groups() if x}
    for m in re.finditer(r"\b(\d{1,3})[\s-]*(day|week|month|year)s?\b", t, re.I):
        found.add(m.group(1) + m.group(2).lower())
    return found


def _write_phases(sub: dict, structure: dict, reqs: dict, need: list[dict], state: dict, on_batch, on_text):
    """"per_phase": when the RFP runs in two or more phases, write each phase on its own: its heading, its milestone
    rows copied from the RFP, then the model's paragraphs. A sentence with a month or duration that the RFP does
    not give for that phase is dropped. Returns None when the RFP has no phases."""
    spec = sub["per_phase"]
    count = Counter(n for r in reqs.values() for n in [_phase_of(r)] if n)
    phases = sorted(n for n, c in count.items() if c >= 2)
    if len(phases) < 2:
        return None
    quote = sub.get("quote_requirements") or {}
    rows = _quoted_rows({**quote, "max": 80}, reqs) if quote else []
    own = {n: [(t, r) for t, r in rows if _phase_of(r) == n] for n in phases}
    shared = [(t, r) for t, r in rows if _phase_of(r) not in phases]
    for n in phases:                                    # labelled milestones last, in their own order (M1, M2, ...)
        own[n].sort(key=lambda x: (bool(re.match(r"P\d-M\d", x[0])), x[0] if re.match(r"P\d-M\d", x[0]) else ""))
    quoted_ids = {r["id"] for _, r in rows}
    out = _quoted_paragraphs(quote, shared, structure["vendor_short"]) if shared else []
    inputs: list[str] = []
    skip = quote.get("exclude")
    for n in phases:
        scope = [" ".join(r["text"].split())[:250] for r in sorted(reqs.values(), key=lambda r: r["id"])
                 if _phase_of(r) == n and r["id"] not in quoted_ids and "|" not in r["text"]
                 and not (skip and re.search(skip, r["text"], re.I))]
        limit = spec.get("scope_items", 28)
        if len(scope) > limit:                              # spread over the whole phase, not only its first pages
            scope = [scope[i * len(scope) // limit] for i in range(limit)]
        facts = [t for t, _ in own[n] + shared]
        part = {**sub, "one_call": True, "no_placeholders": True, "max_paragraphs": 4, "exact_facts": None,
                "checks": spec.get("checks"), "query": f"Phase {n} scope timeline milestones deliverables",
                "instruction": spec["instruction"].replace("{phase}", str(n))
                + f"\nTimeline and milestones of Phase {n} as the RFP words them:\n" + "\n".join(f"- {f}" for f in facts)
                + f"\nWork and deliverables of Phase {n} in the RFP:\n" + "\n".join(f"- {f}" for f in scope)}
        part["grounding_text"] = " ".join(facts + scope)        # the listed months are supported, not invented
        part.pop("quote_requirements", None)
        paras, ins = write_gaps(part, structure, [r for r in need if _phase_of(r) == n and r["id"] not in quoted_ids],
                                {}, "", state["sources"](), state["ctx_items"](), state["ctx_text"](),
                                on_batch=on_batch, on_text=on_text)
        allowed = _times(" ".join(facts + scope))
        for p in paras:
            p["text"], _ = _drop_sentences(p["text"], lambda x: not _times(x) <= allowed)
        out.append({"text": f"Phase {n}", "kind": "heading", "module": "", "requirement_ids": [], "refs": "", "flags": []})
        if own[n]:
            out += _quoted_paragraphs({"intro": f"Milestones and deliverables of Phase {n} set in the RFP:"}, own[n], structure["vendor_short"])
        out += [p for p in paras if p["text"]]
        inputs += ins
    return out, list(dict.fromkeys(inputs))


def commit_subsection(project, sub: dict, res: dict, structure: dict, sink: _Sink) -> str:
    """Phase 2 (always in order 1.1, 1.2, ...): remove what earlier subsections already said, save, announce.
    Runs only after every earlier subsection has been committed, so the repeat check sees their final text."""
    sid = sub["id"]
    sink.clear_preview()
    if res.get("cached"):
        sink.event({"type": "subsection_cached", "sub": sid, "title": sub["title"]})
        return "cached"
    paragraphs, locked, blocks = res["paragraphs"], res["locked"], res["blocks"]
    if paragraphs and not locked and not sub.get("keep_repeats") and not res.get("quoted"):
        before = len(paragraphs)
        paragraphs = _drop_cross_repeats(project, sid, structure, paragraphs)
        if len(paragraphs) != before or any(any(f.startswith("trimmed_repeats") for f in p.get("flags", [])) for p in paragraphs):
            sink.say(f"[{sid}] repeats of earlier subsections removed or flagged "
                     f"({before - len(paragraphs)} paragraph(s) dropped)")
    if paragraphs and not locked and sub.get("tidy_modules"):
        paragraphs = _tidy_modules(paragraphs, **(sub.get("dedupe") or {}))
    status = "fixed" if locked else ("generated" if paragraphs else "kb_only" if blocks else "empty")
    path = project.path("proposal", f"{sid}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "subsection": sid, "title": sub["title"], "inputs_hash": res["h"], "model": SETTINGS.llm.model,
        "prompt_version": PROMPT_VERSION, "status": status, "kb_blocks": [b["id"] for b in blocks],
        "requirements": [r["id"] for r in res["active"]], "coverage": res["decisions"],
        "paragraphs": paragraphs, "vendor_inputs": res["inputs"],
        "context_only": bool(res["from_context"])},
        ensure_ascii=False, indent=1), encoding="utf-8")
    sink.event({"type": "subsection_done", "sub": sid, "status": status})
    return status


def select_subsections(structure: dict, wanted: list[str] | None) -> list[dict]:
    subs = list(_subs(structure).values())
    if not wanted:
        return subs
    out = []
    for s in subs:
        for w in wanted:
            wl = w.lower().strip()
            if s["id"] == wl or s["id"].startswith(wl + ".") or wl in s["title"].lower():
                out.append(s)
                break
    return out


def run_generate(project, sections: list[str] | None = None, limit: int | None = None,
                 redo: bool = False) -> list[str]:
    structure, reqs = _structure(project), _load_requirements(project)
    mapping = make_mapping(project)
    if mapping["unplaced"]:                        # fails soft: warn, generate the rest, list them as a gap
        print(f"WARNING: {len(mapping['unplaced'])} requirement(s) are UNPLACED (no section). They will be listed "
              "as a gap in the ledger. See proposal/semantic_report.csv; tune SEM_MIN/SEM_GAP, then "
              "`generate --replan --apply-semantic`.", flush=True)
    todo = select_subsections(structure, sections)
    if not todo:
        raise RuntimeError(f"No subsection matches {sections}")
    cache: dict = {}
    if not kb.map_path().exists():
        kb.build_map()
    corpus = kb.rfp_corpus(project)         # RFP text: decides which conditional SCS paragraphs apply
    if not corpus:
        print("  WARNING: no chunks found for this job - conditional SCS paragraphs will all be skipped")
    included, _skipped = kb.select_blocks(kb.load_map(), corpus)

    def lazy(key, fn):
        def get():
            with _LOCK:                                   # first use builds it once, even with parallel workers
                if key not in cache:
                    obj = fn()
                    if _workers() > 1:                    # threads then take turns on retrieval objects
                        if key == "src":
                            obj = [_Locked(o) for o in obj]
                        elif key == "kbi":
                            obj = _Locked(obj)
                    cache[key] = obj
                return cache[key]
        return get
    locked = kb.locked_targets()            # sections taken by a section file: no text is generated there
    state = {"included": lambda: included, "locked": locked,
             "kbi": lazy("kbi", lambda: KBIndex(included)),
             "sources": lazy("src", lambda: open_sources(project)),
             "ctx_items": lazy("ci", lambda: G.deployment_context(state["sources"]())),
             "ctx_text": lazy("ct", lambda: G._fmt_context(state["ctx_items"]()))}
    failed, done, t0 = [], 0, time.time()
    _emit(project, {"type": "run_start", "subsections": [s["id"] for s in todo]})
    todo = [s for s in todo if s.get("section") != "2"]

    sinks = {s["id"]: _Sink(project) for s in todo}
    par = 1 if limit else max(1, min(SETTINGS.generate.parallel_sections, GEN_PARALLEL, len(todo)))

    def work(sub):
        t1 = time.time()
        try:
            return sub, compute_subsection(project, sub, mapping, reqs, structure, state, redo, sinks[sub["id"]]), None, \
                time.time() - t1
        except Exception as e:                                  # reported in order, when its turn comes
            return sub, None, e, time.time() - t1

    def finish(sub, res, err, secs):
        """Runs in order. Returns the status, or None if the subsection failed."""
        sid = sub["id"]
        sinks[sid].clear_preview()
        if err is None:
            try:
                status = commit_subsection(project, sub, res, structure, sinks[sid])
            except Exception as e:
                err = e
        if err is not None:
            print(f"[{sid}] FAILED: {str(err)[:120]}", flush=True)
            if isinstance(err, llm.LLMError) and "unreachable" in str(err):
                raise RuntimeError(str(err)) from err          # tunnel down: stop now
            failed.append({"subsection": sid, "error": str(err)[:200]})
            return None
        print(f"[{sid}] {status:<9} {len(mapping['subsections'].get(sid, [])):>3} req "
              f"({secs:.0f}s)  {sub['title'][:55]}", flush=True)
        return status

    ex = None
    try:
        if par == 1:                                       # one at a time (also used with --limit)
            for sub in todo:
                if limit and done >= limit:
                    break
                sinks[sub["id"]].go_live()
                if finish(*work(sub)) not in (None, "cached"):
                    done += 1
        else:                                              # written in parallel, shown and saved in order
            print(f"Writing up to {par} subsections at a time (at most {_workers()} LLM calls in "
                  "flight); they appear in order 1.1, 1.2, 1.3 ...", flush=True)
            ex = ThreadPoolExecutor(par)
            futs = [(s, ex.submit(work, s)) for s in todo]
            for sub, fut in futs:
                sinks[sub["id"]].go_live()                 # this one is next in order: stream it
                finish(*fut.result())
    finally:
        if ex is not None:
            ex.shutdown(wait=False, cancel_futures=True)
        _emit(project, {"type": "run_end", "failed": len(failed)})
        for s in cache.get("src", []):
            s.close()
        build_ledger(project, reqs, mapping, structure, failed, time.time() - t0)
    if failed:
        raise RuntimeError(f"{len(failed)} subsection(s) failed - run again to retry them "
                           "(finished ones are kept).")
    return ["proposal/ledger.json", "proposal/ledger.csv", "proposal/report.json"]


def print_plan(project, replan: bool = False, apply_semantic: bool = False) -> None:
    structure, reqs = _structure(project), _load_requirements(project)
    m = make_mapping(project, replan, apply_semantic)
    kbm, _sk = kb.select_blocks(kb.load_map(), kb.rfp_corpus(project))
    print(f"Mapping file: {project.path('proposal', 'mapping.json')}  (edit it, then generate)\n")
    calls = 0
    locked = kb.locked_targets()
    for sid, sub in _subs(structure).items():
        ids = m["subsections"].get(sid, [])
        blocks = [b for b in kbm if b["target"] == sid]
        is_locked = sid in locked
        cov = math.ceil(len(ids) / 6) if blocks and not is_locked else 0
        ctx = (not ids) and (sub.get("context_only") or not blocks)
        skipped = ctx and not _writes_when_empty(sub)
        wr = 0 if is_locked else (len(G._batches([reqs[i] for i in ids])) if ids else (
            1 if (ctx and not skipped) else 0))
        calls += cov + wr
        note = ("FIXED section file: no text generated" if is_locked else
                "NO requirements, no instruction: skipped (no LLM call)" if skipped else
                ("KB text" if blocks else "") + (" + RFP context" if (ctx and not skipped) else ""))
        print(f"  {sid:<5} {len(ids):>3} req  {len(blocks):>2} KB blocks  ~{cov + wr:>2} LLM calls  "
              f"{sub['title'][:52]}  {note}")
    if m["unplaced"]:
        print(f"\nUNPLACED ({len(m['unplaced'])}): no section chosen - listed in the ledger as a gap, nothing is written for them:")
        for i in m["unplaced"]:
            pl = m.get("placements", {}).get(i, {})
            print(f"  {i}  {pl.get('reason', '')}  {reqs[i]['text'][:100] if i in reqs else ''}")
    print(f"\nNot placed in any subsection: {len(m['unplaced'])} | "
          f"commercial terms: {len(m['commercial'])} | compliance matrix: {len(m['compliance'])} | "
          f"duplicates skipped: {len(m['duplicates'])} | excluded: {len(m['excluded'])}")
    print(f"Estimated LLM calls: {calls} (about {calls * 40 // 60}-{calls * 70 // 60} min on a Colab T4)")


LEDGER_FIELDS = ["requirement_id", "priority", "category", "title", "source", "subsection", "kb_blocks",
                 "response_ref", "coverage_status", "verification_status", "notes"]


def build_ledger(project, reqs: dict, mapping: dict, structure: dict, failed: list, seconds: float) -> None:
    subs = _subs(structure)
    files = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in project.path("proposal").glob("[0-9]*.json")}
    rows, where = [], {}
    for sid, ids in mapping["subsections"].items():
        for i in ids:
            where[i] = sid
    for rid, r in reqs.items():
        row = {"requirement_id": rid, "priority": r["priority"], "category": r["category"],
               "title": r["title"], "source": _ref(r), "subsection": "", "kb_blocks": "",
               "response_ref": "", "coverage_status": "", "verification_status": "pending", "notes": ""}
        if rid in where:
            sid = where[rid]
            f = files.get(sid)
            row["subsection"] = f"{sid} {subs[sid]['title']}"
            if not f:
                row["coverage_status"] = "pending"
            else:
                d = f["coverage"].get(rid)
                idx = [n for n, p in enumerate(f["paragraphs"], 1) if rid in p["requirement_ids"]]
                row["response_ref"] = f"proposal/{sid}.json#p" + ",".join(map(str, idx)) if idx else ""
                if d and d["status"] == "covered":
                    row["coverage_status"] = "covered_by_kb"
                    row["kb_blocks"] = ",".join(d["evidence_blocks"])
                    row["notes"] = "review: confirm the KB text answers this" if r["priority"] == "mandatory" else ""
                elif idx:
                    row["coverage_status"] = "partial_kb+generated" if d and d["status"] == "partial" else "generated"
                    row["kb_blocks"] = ",".join(d["evidence_blocks"]) if d else ""
                elif f.get("status") == "fixed":
                    row["coverage_status"] = "fixed_section_gap"
                    row["kb_blocks"] = ",".join(d["evidence_blocks"]) if d else ""
                    row["notes"] = ("section text is fixed (nothing generated); the approved text answers this "
                                    f"{'only in part' if d and d['status'] == 'partial' else 'not at all'}: SCS to review")
                else:
                    row["coverage_status"] = "not_addressed"
                    row["notes"] = "no response was produced: regenerate this subsection"
        elif rid in mapping["duplicates"]:
            dup = mapping["duplicates"][rid]
            row["coverage_status"], row["notes"] = "duplicate", f"same as {dup}"
            row["subsection"] = where.get(dup, "")
        elif rid in mapping["unplaced"]:
            pl = mapping.get("placements", {}).get(rid, {})
            row["coverage_status"] = "unplaced"
            row["notes"] = ("GAP - not placed in any section: " + (pl.get("reason") or "no rule or semantic match") +
                            (" | top3: " + ", ".join(f"{t['section']}={t['score']}" for t in pl.get("top3", []))
                             if pl.get("top3") else ""))
        elif rid in mapping["commercial"]:
            row["coverage_status"], row["notes"] = "commercial", "bid / contract term: not a technical response"
        elif rid in mapping["compliance"]:
            row["coverage_status"], row["notes"] = "compliance_matrix", "eligibility / evidence item"
        else:
            row["coverage_status"] = "excluded"
            row["notes"] = next((e["reason"] for e in mapping["excluded"] if e["id"] == rid), "")
        rows.append(row)
    out = project.path("proposal")
    out.mkdir(parents=True, exist_ok=True)
    (out / "ledger.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    with (out / "ledger.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS)
        w.writeheader()
        w.writerows(rows)
    flags = Counter(f.split(":")[0] for fl in files.values() for p in fl["paragraphs"] for f in p["flags"])
    n_ph = sum(p["text"].count(G.PH) for fl in files.values() for p in fl["paragraphs"])
    report = {"requirements": len(rows), "by_status": dict(Counter(r["coverage_status"] for r in rows)),
              "subsections": {k: v["status"] for k, v in sorted(files.items(), key=lambda kv: [int(x) for x in kv[0].split(".")])},
              "vendor_confirm_placeholders": n_ph, "flags": dict(flags), "failed": failed,
              "seconds_this_run": round(seconds)}
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    with (out / "vendor_inputs.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["subsection", "what_scs_must_provide", "your_answer"])
        for k, fl in files.items():
            for x in fl["vendor_inputs"]:
                w.writerow([k, x, ""])
    print(f"Ledger: {len(rows)} requirements {report['by_status']} | {n_ph} [VENDOR TO CONFIRM] | flags {dict(flags)}")


# ---------------------------------------------------------------------------------------------------------------
# 1.4 tidy-up (structure key "tidy_modules"): no "module:" prefix, no repeated sentences across/within modules.
# Runs on the saved paragraphs, so it also cleans an already generated 1.4 without calling the model again.
# ---------------------------------------------------------------------------------------------------------------
_MOD_PREFIX_RE = re.compile(r"^\s*module\s*:\s*", re.I)
_TIDY_STOP = set("""the and of to in for with all on at as be a an or by shall must should vendor vendors system solution
provide provision ensure including scs will would module modules can also it its this that these those hed which are is
from into their each such any more under enable enables allow allows support supports include includes used use uses
able have has been being per via""".split())
_BACKUP_PH_RE = re.compile(r"\s*\[VENDOR TO CONFIRM:\s*proposed backup frequency\s*\]", re.I)
_DESCRIBE_PH_RE = re.compile(r"\s*\[VENDOR TO CONFIRM:\s*SCS to describe how[^\]]*\]", re.I)


def _tidy_tokens(s: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", s.lower()):
        if w in _TIDY_STOP or len(w) < 3:
            continue
        out.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return out


def _strip_module_prefix(text: str, module: str) -> str:
    """'module: Name (RFP description). The Name module will ...' -> 'The Name module will ...'"""
    if not _MOD_PREFIX_RE.match(text or ""):
        return text
    t = _MOD_PREFIX_RE.sub("", text.strip(), 1)
    name = (module or "").strip()
    if name and t.lower().startswith(name.lower()):
        rest = t[len(name):]
        rest = rest.lstrip(" \n\t")
        if rest.startswith("("):                            # the RFP's own description of the module, in brackets
            depth = 0
            for i, ch in enumerate(rest):
                depth += (ch == "(") - (ch == ")")
                if depth == 0:
                    rest = rest[i + 1:]
                    break
        rest = rest.lstrip(" .:-\n\t")
        if rest:
            return rest
    return t.strip()


def _merge_short_paragraphs(paras: list[dict], soft: int = 700, hard: int = 1200, tiny: int = 200) -> list[dict]:
    """Join the one- or two-line paragraphs of a module into readable paragraphs (about 3 to 6 sentences).
    A paragraph is only joined with a neighbour of the same module; headings and bullet lists are never joined."""
    out: list[dict] = []
    cur: dict | None = None

    def flush() -> None:
        nonlocal cur
        if cur is not None:
            out.append(cur)
            cur = None

    for p in paras:
        if p.get("kind") == "heading":
            flush()
            out.append(p)
            continue
        if p.get("kind") == "list" or not (p.get("text") or "").strip() or _is_lead_in(p):
            flush()
            out.append(p)
            continue
        if cur is None:
            cur = dict(p)
            continue
        n = len(cur["text"])
        join = (len(p["text"]) <= tiny and n + len(p["text"]) <= hard + 300) or (n < soft and n + len(p["text"]) <= hard)
        if join:
            cur["text"] = cur["text"].rstrip() + " " + p["text"].lstrip()
            cur["requirement_ids"] = list(dict.fromkeys(list(cur.get("requirement_ids", [])) + list(p.get("requirement_ids", []))))
            refs = [x.strip() for x in (cur.get("refs", "") + ";" + p.get("refs", "")).split(";") if x.strip()]
            cur["refs"] = "; ".join(dict.fromkeys(refs))
            cur["flags"] = list(dict.fromkeys(list(cur.get("flags", [])) + list(p.get("flags", []))))
        else:
            flush()
            cur = dict(p)
    flush()
    return out


_OVERVIEW_RE = re.compile(r"\bwill (?:provide|be) an? [\w ,\-]{0,60}?\b(?:platform|system|application)\b", re.I)
_BENEFIT_RE = re.compile(r"^(?:These (?:reports|features|updates)|This)\s+will\s+(?:also\s+)?"
                         r"(?:support|assist|enhance|enable|ensure|streamline|improve|provide (?:transparency|flexibility))\b", re.I)


def _tidy_modules(paragraphs: list[dict], jaccard: float = 0.55, contain: float = 0.75) -> list[dict]:
    """Remove the 'module:' prefix, the stray placeholders and every sentence that restates an earlier one
    (token Jaccard >= 0.55, or one sentence contained at >= 0.75 in the other). Requirement ids of a removed
    sentence move to the paragraph that already says it, so no requirement loses its answer."""
    paras = [dict(p) for p in paragraphs]
    kept: list[tuple[set, dict]] = []
    out: list[dict] = []
    last_body: dict | None = None
    introduced: dict[str, dict] = {}                        # module -> paragraph that already says what it is
    said: set[str] = set()                                  # acronyms in the sentences kept so far

    def give(owner: dict | None, p: dict) -> None:
        if owner is None or owner is p:
            return
        for i in p.get("requirement_ids", []):
            if i not in owner.setdefault("requirement_ids", []):
                owner["requirement_ids"].append(i)
        refs = [x.strip() for x in (owner.get("refs", "") + ";" + p.get("refs", "")).split(";") if x.strip()]
        owner["refs"] = "; ".join(dict.fromkeys(refs))

    for p in paras:
        if p.get("kind") == "heading" or not (p.get("text") or "").strip() or _is_lead_in(p):
            out.append(p)                                   # headings and the section's one-sentence lead-in are kept as they are
            continue
        text = _strip_module_prefix(p["text"], p.get("module", ""))
        text = _BACKUP_PH_RE.sub("", text)
        text = _DESCRIBE_PH_RE.sub("", text).strip()
        sents = [s for s in G.SENT_RE.split(text) if s and s.strip()]
        keep, dropped, owners = [], 0, []
        for s in sents:
            t = _tidy_tokens(s)
            hit = None
            mod = p.get("module") or ""
            if G.PH not in s and _BENEFIT_RE.match(s.strip()):          # "These reports will support ...": says nothing
                hit = p
            elif mod and G.PH not in s and _OVERVIEW_RE.search(s):      # the module is introduced once
                hit = introduced.get(mod)
                introduced.setdefault(mod, p)
            if hit is None and len(t) >= 5 and G.PH not in s:
                for e, owner in kept:
                    inter = len(t & e)
                    if inter and (inter / len(t | e) >= jaccard or inter / min(len(t), len(e)) >= contain):
                        hit = owner
                        break
            acr = {a.rstrip("s") for a in re.findall(r"\b[A-Z]{2,}s?\b", s)}
            if hit is not None and not _BENEFIT_RE.match(s.strip()) and acr - said:
                hit = None                                          # it names something not said yet (e.g. NOC)
            if hit is not None:
                dropped += 1
                owners.append(hit)
            else:
                keep.append(s.strip())
                said.update(acr)
                if len(t) >= 5:
                    kept.append((t, p))
        if dropped:
            for o in owners:
                give(o, p)
            p["flags"] = list(p.get("flags", [])) + [f"trimmed_repeats: {dropped} sentence(s) repeated within 1.4"]
        joined = " ".join(keep).strip()
        if keep and dropped and len(joined.split()) < 30 and re.match(
                r"(?i)^(?:this|the|it)\b[^.]{0,80}\b(?:is|will be) used by\b", joined):
            keep = []                                           # only 'who uses it' is left: no capability, drop it
        if keep:
            p["text"] = " ".join(keep).strip()
            out.append(p)
            last_body = p
        else:                                               # nothing left: its requirements stay answered elsewhere
            give(owners[-1] if owners else last_body, p)
    out = _merge_short_paragraphs(out)
    fresh = True                                            # first paragraph under a heading: start with the module's name
    for p in out:
        if p.get("kind") == "heading":
            fresh = True
            continue
        if fresh and p.get("module") and (p.get("text") or "").strip():
            p["text"] = re.sub(r"^(?:It|This(?:\s+(?:module|platform|system|solution))?)\b", p["module"].strip(),
                               p["text"].lstrip(), count=1)
        fresh = False
    # a module heading with no paragraph under it is dropped
    final: list[dict] = []
    for i, p in enumerate(out):
        if p.get("kind") == "heading":
            nxt = out[i + 1] if i + 1 < len(out) else None
            if nxt is None or nxt.get("kind") == "heading":
                continue
        final.append(p)
    return final



def assemble_docx(project) -> list[str]:
    """output/proposal_draft.docx: title, table of contents, the structure, approved SCS text (word for
    word, chosen by kb_rules.yaml and the RFP), generated text, page numbers; then validation/."""
    from rfp_sys.proposal import validate
    structure = _structure(project)                    # job names first: kb.assemble reads them for the title
    files = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in project.path("proposal").glob("[0-9]*.json")}
    tidy_ids = {s["id"] for s in _subs(structure).values() if s.get("tidy_modules")}
    for k in tidy_ids & set(files):                    # already written subsections are cleaned here, no new LLM call
        if files[k].get("paragraphs"):
            files[k]["paragraphs"] = _tidy_modules(files[k]["paragraphs"], **(_subs(structure)[k].get("assemble_dedupe")
                                                                 or _subs(structure)[k].get("dedupe") or {}))
    generated = {k: v["paragraphs"] for k, v in files.items() if v["paragraphs"]}
    out = project.path("output", "proposal_draft.docx")
    out.parent.mkdir(parents=True, exist_ok=True)
    corpus = kb.rfp_corpus(project)
    res = kb.assemble(out, generated=generated, corpus=corpus)
    chk = kb.verify(out, res["placed"])
    bad = [r for r in chk if r["status"] != "ok"]
    rep = validate.write_report(project, res, chk, files, _load_requirements(project), structure, corpus, out)
    print(f"Draft: {out}\nApproved SCS text: {len(chk) - len(bad)}/{len(chk)} segments identical to source"
          + (f", {len(bad)} PROBLEMS" if bad else ""))
    print(f"[VENDOR TO CONFIRM] in the document: {rep['vendor_confirm_placeholders']} | held back SCS text: "
          f"{len(rep['held_back_scs_text'])} | problems: {len(rep['problems'])} | warnings: {len(rep['warnings'])}")
    print(f"Read: {project.path('validation', 'validation_report.md')}")
    try:
        marked = mark_vendor_placeholders(out)                  # after validation: the report reads the plain text
        print(f"{marked} [VENDOR TO CONFIRM] marked in red in the Word file, each with an instruction and an example")
    except Exception as e:
        print(f"  (could not colour the placeholders: {type(e).__name__}: {str(e)[:100]})")
    missing = [s for s in _subs(structure) if s not in files]
    if missing:
        print(f"Not generated yet: {', '.join(missing)}")
    return [str(out.relative_to(project.dir)), "validation/validation_report.md", "validation/vendor_confirm.csv"]