"""Phase 6 (new) - approved SCS knowledge base: exact copy into the proposal.

The KB is a set of approved DOCX files in SETTINGS.kb_dir. Nothing in them is rewritten:

  1. build_map()   splits every DOCX into units (by heading), maps each unit to a proposal
                   subsection of proposal_structure.json by heading text, and cuts units into
                   SEGMENTS following kb_rules.yaml (the file YOU edit): a segment can go to
                   another subsection, be fixed / conditional (only if the RFP mentions given
                   terms) / held back until you confirm it, and table rows can be filtered.
                   Result: <kb_dir>/kb_map.json (generated) and kb_paragraph_map.csv.
  2. select_blocks() applies the rules to the RFP text of the job.
  3. assemble()    copies each chosen segment's Word XML (formatting, bullets, tables, images,
                   embedded objects) into the proposal at its subsection, builds the title block,
                   table of contents and page-number footer. Every copied segment is wrapped in
                   a hidden bookmark  kb_<id>.
     Names: an approved DOCX may hold {client_name} and {project_name}. They are filled in the COPY only
                   (the DOCX files are never edited): the client from the RFP (set_overrides: client_short),
                   the project from the RFP (project_name). A name that is not known becomes a highlighted
                   [VENDOR TO CONFIRM: ...]. Every fill is listed in assemble()["token_fills"].
  4. verify()      re-reads the proposal file, finds each bookmark and compares the text hash,
                   paragraph / table / drawing counts with the source.

    python cli.py kb            # rebuild kb_map.json + kb_paragraph_map.csv and print the segments
    python cli.py kb --preview  # also assemble data/knowledge_base/kb_preview.docx (every segment,
                                # conditions ignored) and verify the copy
"""
from __future__ import annotations

import copy
from collections import Counter
import hashlib
import json
import re
from pathlib import Path

import docx
from docx.enum.text import WD_COLOR_INDEX
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from rfp_sys.config import SETTINGS

STRUCTURE_FILE = Path(__file__).resolve().parents[2] / "resources" / "proposal_structure.json"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
P, TBL = qn("w:p"), qn("w:tbl")


# ------------------------------------------------------------------ structure
_OVERRIDES: dict = {}                     # per-job client / vendor / project names (job_meta.json)
OVERRIDE_KEYS = ("client_short", "project_name", "vendor_name", "vendor_short", "vendor_full",
                 "project_title", "proposal_title")


def set_overrides(meta: dict | None) -> None:
    """Names of THIS job, applied on top of proposal_structure.json by every load_structure() call."""
    _OVERRIDES.clear()
    _OVERRIDES.update({k: v for k, v in (meta or {}).items() if k in OVERRIDE_KEYS and v})


def load_structure() -> dict:
    s = json.loads(STRUCTURE_FILE.read_text(encoding="utf-8"))
    s.update(_OVERRIDES)
    return s


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower().replace("&", "and"))


def _targets(structure: dict) -> dict[str, str]:
    """normalised heading text -> section / subsection id"""
    out = {}
    for s in structure["sections"]:
        out[_norm(s["title"])] = s["id"]
        for sub in s["subsections"]:
            out[_norm(sub["title"])] = sub["id"]
    return out


# ------------------------------------------------------- {client_name} / {project_name}
TOKEN_RE = re.compile(r"\{(client_name|project_name)\}")
ANY_BRACE_RE = re.compile(r"\{[^{}\n]{1,40}\}")
TOKEN_LABEL = {"client_name": "client name", "project_name": "project name"}
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def token_values() -> tuple[dict[str, str], set[str]]:
    """({token: text to write}, tokens whose name is not known). An unknown name is written as a
    [VENDOR TO CONFIRM: ...] placeholder, never as a guess."""
    client = str(load_structure().get("client_short") or "").strip()
    known = {"client_name": "" if "{" in client else client,
             "project_name": str(_OVERRIDES.get("project_name") or "").strip()}
    missing = {k for k, v in known.items() if not v}
    return ({k: v or f"[VENDOR TO CONFIRM: {TOKEN_LABEL[k]} not found in the RFP - SCS to supply]"
             for k, v in known.items()}, missing)


def fill_text(text: str, vals: dict[str, str]) -> str:
    return TOKEN_RE.sub(lambda m: vals[m.group(1)], text)


def _own_runs_text(p) -> list:
    """w:t elements of this paragraph only (a text box inside it is its own paragraph)."""
    return [t for t in p.iter(qn("w:t")) if next(t.iterancestors(P)) is p]


def _highlight_placeholder(run) -> None:
    """Split a run around its [VENDOR TO CONFIRM ...] text and mark that part bold + yellow."""
    from docx.text.run import Run
    ts = run.findall(qn("w:t"))
    if len(ts) != 1 or len([c for c in run if c.tag != qn("w:rPr")]) != 1:
        return
    text = ts[0].text or ""
    m = PH_SPLIT_RE.search(text)
    if not m:
        return
    for part, before in ((text[:m.start()], True), (text[m.end():], False)):
        if part:
            c = copy.deepcopy(run)
            c.find(qn("w:t")).text = part
            c.find(qn("w:t")).set(XML_SPACE, "preserve")
            (run.addprevious if before else run.addnext)(c)
            if not before and PH_SPLIT_RE.search(part):
                _highlight_placeholder(c)                 # a second gap in the same run
    ts[0].text = m.group(0)
    f = Run(run, None).font
    f.bold = True
    f.highlight_color = WD_COLOR_INDEX.YELLOW


def fill_element(node, vals: dict[str, str], missing: set[str], log: Counter) -> None:
    """Replace {client_name} / {project_name} in a copied element. The text is matched across runs; the name
    takes the formatting of the run where the token starts; runs without a token are not touched."""
    for p in list(node.iter(P)):
        ts = _own_runs_text(p)
        texts = [t.text or "" for t in ts]
        matches = list(TOKEN_RE.finditer("".join(texts)))
        if not matches:
            continue
        bounds, pos = [], 0
        for x in texts:
            bounds.append((pos, pos + len(x)))
            pos += len(x)
        new = list(texts)
        for m in reversed(matches):                      # last match first: earlier offsets stay valid
            s_, e_ = m.span()
            i = next(k for k, (a, b) in enumerate(bounds) if a <= s_ < b)
            j = next(k for k, (a, b) in enumerate(bounds) if a < e_ <= b)
            tail = new[j][e_ - bounds[j][0]:]
            new[i] = new[i][: s_ - bounds[i][0]] + vals[m.group(1)] + (tail if i == j else "")
            if i != j:
                new[j] = tail
                for k in range(i + 1, j):
                    new[k] = ""
            log[m.group(1)] += 1
        for t, old, nw in zip(ts, texts, new):
            if nw != old:
                t.text = nw
                t.set(XML_SPACE, "preserve")
        if any(m.group(1) in missing for m in matches):
            for r in {t.getparent() for t in ts if "[VENDOR TO CONFIRM" in (t.text or "")}:
                _highlight_placeholder(r)


def _check_tokens(els: list, label: str, warnings: list[str]) -> None:
    """A {...} in approved text that is not exactly {client_name} / {project_name} (a typo such as
    {Client_Name}) would be copied as plain text: say so."""
    seen = set()
    for e in els:
        for x in ANY_BRACE_RE.findall(_text(e)):
            if not TOKEN_RE.fullmatch(x) and x not in seen:
                seen.add(x)
                warnings.append(f"{label}: '{x}' looks like a placeholder but is not {{client_name}} or "
                                "{project_name}; it will be copied as text")


# ------------------------------------------------------------- reading a DOCX
def _elements(doc) -> list:
    return [e for e in doc.element.body if e.tag in (P, TBL)]


def _text(el) -> str:
    ps = [el] if el.tag == P else el.findall(".//" + P)
    return "\n".join("".join(t.text or "" for t in p.iter(qn("w:t"))) for p in ps)


def _n_drawings(el) -> int:
    return sum(len(el.findall(".//" + qn(t))) for t in ("w:drawing", "w:pict", "w:object"))


def _heading_level(doc, el) -> int | None:
    if el.tag != P:
        return None
    m = re.match(r"Heading (\d)", docx.text.paragraph.Paragraph(el, doc).style.name or "")
    return int(m.group(1)) if m else None


def _blank(el) -> bool:
    return not _text(el).strip() and not _n_drawings(el)


def _stats(els: list) -> dict:
    return {"paragraphs": sum(1 for e in els if e.tag == P),
            "tables": sum(1 for e in els if e.tag == TBL),
            "drawings": sum(_n_drawings(e) for e in els)}


def _hash(els: list, vals: dict[str, str] | None = None) -> str:
    """Text hash of elements; with vals, of the text as it reads after the names are filled in."""
    texts = (_text(e) for e in els)
    if vals:
        texts = (fill_text(t, vals) for t in texts)
    return hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()


def split_units(path: Path) -> list[dict]:
    """Units of one DOCX: preamble (text under the document title), one per sub-heading,
    or the whole document when it has no sub-headings."""
    doc = docx.Document(path)
    els = _elements(doc)
    levels = [_heading_level(doc, e) for e in els]
    h1 = next((i for i, l in enumerate(levels) if l == 1), None)
    if h1 is None:
        return []
    title = _text(els[h1]).strip()
    subs = [i for i, l in enumerate(levels) if l and l >= 2 and i > h1]
    units = []

    def add(kind, name, a, b):
        while a < b and _blank(els[a]):
            a += 1
        while b > a and _blank(els[b - 1]):
            b -= 1
        if a < b:
            units.append({"kind": kind, "unit": name, "title": title, "start": a, "end": b,
                          "hash": _hash(els[a:b]), "stats": _stats(els[a:b]),
                          "preview": _text(els[a]).strip()[:90]})

    if not subs:
        add("doc", title, h1 + 1, len(els))
    else:
        add("preamble", title, h1 + 1, subs[0])
        for k, i in enumerate(subs):
            add("sub", _text(els[i]).strip(), i + 1, subs[k + 1] if k + 1 < len(subs) else len(els))
    return units


# ------------------------------------------------------------------- the map
RULES_NOTE = "generated from the DOCX files + kb_rules.yaml - edit kb_rules.yaml, not this file"


def map_path() -> Path:
    return Path(SETTINGS.kb_dir) / "kb_map.json"


def rules_path() -> Path:
    return Path(SETTINGS.kb_dir) / "kb_rules.yaml"


def load_rules() -> dict:
    import yaml
    p = rules_path()
    if not p.exists():
        return {}
    return (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("units", {}) or {}


def load_map() -> list[dict]:
    return json.loads(map_path().read_text(encoding="utf-8"))["blocks"]


def _find(texts: list[str], start: int, end: int, anchor: str) -> int | None:
    for i in range(start, end):
        if texts[i].startswith(anchor):
            return i
    return None


def segment_unit(els: list, u: dict, rules: list[dict], warnings: list[str]) -> list[tuple]:
    """Cut one heading unit into (start, end, rule|None) segments following kb_rules.yaml."""
    texts = [_text(e).strip() for e in els]
    a0, b0 = u["start"], u["end"]
    spans, cursor = [], a0
    for r in rules:
        a = _find(texts, cursor, b0, r["from"])
        if a is None:
            warnings.append(f"rule not matched in '{u['unit']}': from '{r['from'][:50]}' "
                            "(text changed, or the rules are not in document order)")
            continue
        if r.get("count"):
            n, b = 0, a
            while b < b0 and n < int(r["count"]):
                n += 0 if _blank(els[b]) else 1
                b += 1
        elif r.get("until"):
            b = _find(texts, a + 1, b0, r["until"])
            if b is None:
                warnings.append(f"rule in '{u['unit']}': until '{r['until'][:50]}' not found; "
                                "ran to the end of the unit")
                b = b0
        else:
            b = b0
        if a > cursor:
            spans.append((cursor, a, None))
        spans.append((a, b, r))
        cursor = b
    if cursor < b0:
        spans.append((cursor, b0, None))
    out = []
    for a, b, r in spans:
        while a < b and _blank(els[a]):
            a += 1
        while b > a and _blank(els[b - 1]):
            b -= 1
        if a < b:
            out.append((a, b, r))
    return out


# A DOCX whose name starts with a section number ("1.3_Proposed_Solution_Methodology.docx",
# "5.0_Proposed_Security_and_Compliances.docx") IS the text of that section: it is placed there word for
# word and the LLM writes nothing for it. "5.0" means the section itself (text under the "5." heading).
SECTION_FILE_RE = re.compile(r"^(\d+\.\d+|\d+)(?=[ _-])")


def section_target(name: str) -> str | None:
    m = SECTION_FILE_RE.match(Path(name).name)
    if not m:
        return None
    num = m.group(1)
    return num[:-2] if num.endswith(".0") else num


def kb_files() -> tuple[list[Path], list[Path]]:
    """(rule-based source DOCX files, section files). Section files may sit in the knowledge-base
    folder itself or in its 'sections' subfolder."""
    root = Path(SETTINGS.kb_dir)
    found = [f for d in (root, root / "sections") if d.is_dir() for f in sorted(d.glob("*.docx"))
             if not f.name.startswith("~$") and f.name != "kb_preview.docx"]
    sections = [f for f in found if section_target(f.name)]
    sources = [f for f in found if f.parent == root and not section_target(f.name)]
    key = lambda f: [int(x) for x in (section_target(f.name) or "0").split(".")]
    return sources, sorted(sections, key=key)


def _section_blocks(structure: dict, warnings: list[str], notes: list[str]) -> list[dict]:
    titles = {s["id"]: s["title"] for s in structure["sections"]}
    titles.update({x["id"]: x["title"] for s in structure["sections"] for x in s["subsections"]})
    root, out = Path(SETTINGS.kb_dir), []
    for f in kb_files()[1]:
        target = section_target(f.name)
        if target not in titles:
            warnings.append(f"{f.name}: no section '{target}' in proposal_structure.json - file ignored")
            continue
        doc = docx.Document(f)
        els = _elements(doc)
        a, b = 0, len(els)
        while a < b and _blank(els[a]):
            a += 1
        if a < b and els[a].tag == P and _heading_level(doc, els[a]) is not None:
            h, t = _norm(_text(els[a])), _norm(titles[target])
            if h and (h == t or h.endswith(t) or t.endswith(h)):
                a += 1                                   # the structure supplies the heading
            else:
                notes.append(f"{f.name}: first line '{_text(els[a]).strip()[:50]}' is a heading that does not "
                             f"match '{titles[target]}'; it was kept as text")
        while a < b and _blank(els[a]):
            a += 1
        while b > a and _blank(els[b - 1]):
            b -= 1
        if a >= b:
            warnings.append(f"{f.name}: no content after the heading")
            continue
        part = els[a:b]
        _check_tokens(part, f.name, warnings)
        out.append({"doc": f.relative_to(root).as_posix(), "kind": "section", "unit": titles[target],
                    "title": titles[target], "start": a, "end": b, "hash": _hash(part), "stats": _stats(part),
                    "preview": _text(part[0]).strip()[:90], "target": target, "category": "fixed",
                    "when": [], "confirm": False, "confirmed": False, "position": "start", "note": "",
                    "table_rows": [], "id": "sec" + target.replace(".", "_")})
    return out


def build_map(force: bool = False) -> list[dict]:
    """kb_map.json = one entry per SEGMENT (a run of approved paragraphs with one target subsection
    and one inclusion rule). Section files (named 1.3_..., 5.0_...) become one segment each and take
    their section over: rule-based segments aimed at the same section are dropped. `force` is kept for
    compatibility: the map is always rebuilt."""
    structure, targets = load_structure(), _targets(load_structure())
    rules, warnings, notes = load_rules(), [], []
    blocks = []
    for f in kb_files()[0]:
        doc = docx.Document(f)
        els = _elements(doc)
        for u in split_units(f):
            auto = targets.get(_norm(u["unit"])) if u["kind"] != "preamble" else targets.get(_norm(u["title"]))
            urule = rules.get(u["unit"], {})
            unit_target = urule.get("target", auto)
            for a, b, r in segment_unit(els, u, urule.get("rules", []), warnings):
                r = r or {}
                part = els[a:b]
                _check_tokens(part, f"{f.name} / {u['unit']}", warnings)
                blocks.append({
                    "doc": f.name, "kind": u["kind"], "unit": u["unit"], "title": u["title"],
                    "start": a, "end": b, "hash": _hash(part), "stats": _stats(part),
                    "preview": _text(part[0]).strip()[:90],
                    "target": r.get("target", unit_target),
                    "category": r.get("category", "fixed"), "when": list(r.get("when") or []),
                    "confirm": bool(r.get("confirm", False)), "confirmed": bool(r.get("confirmed", False)),
                    "position": r.get("position", "start"), "note": r.get("note", ""),
                    "table_rows": r.get("table_rows") or []})
    sec = _section_blocks(structure, warnings, notes)
    taken = {b["target"] for b in sec}
    dropped = [b for b in blocks if b["target"] in taken]
    if dropped:
        by = Counter((b["doc"], b["target"]) for b in dropped)
        notes += [f"{n} rule-based segment(s) of {d} aimed at {t} dropped: {t} is taken by its section file"
                  for (d, t), n in sorted(by.items())]
    blocks = [b for b in blocks if b["target"] not in taken] + sec
    blocks.sort(key=lambda b: ([int(x) for x in b["target"].split(".")] if b["target"] else [99], b["kind"] != "section"))
    seq = 0
    for b in blocks:
        if b["kind"] != "section":
            seq += 1
            b["id"] = f"kb{seq:02d}"
    map_path().write_text(json.dumps({"structure_version": structure["version"], "note": RULES_NOTE,
                                      "warnings": warnings, "notes": notes, "blocks": blocks},
                                     indent=1, ensure_ascii=False), encoding="utf-8")
    return blocks


def map_notes() -> list[str]:
    try:
        return json.loads(map_path().read_text(encoding="utf-8")).get("notes", [])
    except Exception:
        return []


def locked_targets(blocks: list[dict] | None = None) -> set[str]:
    """Sections / subsections whose text comes from a section file: the LLM writes nothing there."""
    blocks = blocks if blocks is not None else load_map()
    return {b["target"] for b in blocks if b.get("kind") == "section" and b.get("target")}


def map_warnings() -> list[str]:
    try:
        return json.loads(map_path().read_text(encoding="utf-8")).get("warnings", [])
    except Exception:
        return []


# ------------------------------------------------------- inclusion decisions
def term_hit(term: str, corpus: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + term, corpus, re.I) is not None


def decide(rule: dict, corpus: str, include_all: bool = False) -> tuple[bool, str]:
    """(included?, reason) for a segment or a table row (anything with category/when/confirm)."""
    if include_all:
        return True, "preview: everything"
    if rule.get("confirm") and not rule.get("confirmed"):
        return False, "held back: needs your confirmation (confirmed: true in kb_rules.yaml)"
    if rule.get("category") == "conditional":
        when = rule.get("when") or []
        hits = [t for t in when if term_hit(t, corpus)]
        if hits:
            return True, "RFP mentions: " + ", ".join(hits[:4])
        return False, "RFP does not mention any of: " + ", ".join(when[:6])
    return True, "fixed"


def _rows(tbl) -> list:
    return tbl.findall(qn("w:tr"))


def _row_text(tr) -> str:
    cell = tr.find(qn("w:tc"))
    return "".join(t.text or "" for t in cell.iter(qn("w:t"))).strip() if cell is not None else ""


def row_decisions(block: dict, tbl, corpus: str, include_all: bool) -> list[tuple[int, bool, str, str]]:
    """[(row index, kept?, reason, first cell text)] for a table; row 0 (header) is always kept."""
    out = []
    for i, tr in enumerate(_rows(tbl)):
        label = _row_text(tr)
        if i == 0:
            out.append((i, True, "header", label))
            continue
        rule = next((r for r in block.get("table_rows", []) if re.search(r["row_match"], label)), None)
        ok, why = decide(rule, corpus, include_all) if rule else (True, "fixed")
        out.append((i, ok, why, label))
    return out


def segment_elements(els: list, block: dict) -> list:
    """The source elements of a segment. A table loses the rows excluded by `keep_rows`."""
    part = els[block["start"]:block["end"]]
    keep = block.get("keep_rows")
    if keep is None:
        return part
    out = []
    for e in part:
        if e.tag == TBL:
            e = copy.deepcopy(e)
            for i, tr in enumerate(_rows(e)):
                if i not in keep:
                    e.remove(tr)
        out.append(e)
    return out


def select_blocks(blocks: list[dict] | None = None, corpus: str = "",
                  include_all: bool = False) -> tuple[list[dict], list[dict]]:
    """Apply the rules to the RFP text: (included segments, skipped segments with a reason).
    Included segments of tables carry keep_rows / rows_skipped."""
    blocks = blocks if blocks is not None else load_map()
    included, skipped = [], []
    for b in blocks:
        if not b.get("target"):
            continue
        ok, why = decide(b, corpus, include_all)
        if not ok:
            skipped.append({**b, "why": why})
            continue
        item = {**b, "why": why, "keep_rows": None, "rows_skipped": []}
        _, els = _load_source(b["doc"])
        for e in els[b["start"]:b["end"]]:
            if e.tag == TBL and b.get("table_rows"):
                dec = row_decisions(b, e, corpus, include_all)
                item["keep_rows"] = {i for i, ok_, _, _ in dec if ok_}
                item["rows_skipped"] = [{"row": lab, "why": w} for _, ok_, w, lab in dec if not ok_]
        included.append(item)
    return included, skipped


def rfp_corpus(project) -> str:
    """All RFP text of the job (the chunks), used to test the 'when RFP mentions' conditions."""
    p = project.path("chunks", "chunks.jsonl")
    if not p.exists():
        return ""
    return "\n".join(json.loads(l).get("text", "") for l in p.read_text(encoding="utf-8").splitlines() if l.strip())


# ------------------------------------------------------- block text passages
_SRC_CACHE: dict = {}


def _load_source(name: str) -> tuple:
    path = Path(SETTINGS.kb_dir) / name
    key = (str(path), path.stat().st_mtime)
    if key not in _SRC_CACHE:
        d = docx.Document(path)
        _SRC_CACHE[key] = (d, _elements(d))
    return _SRC_CACHE[key]


def _unit_text(el) -> str:
    """Plain text of a paragraph or table (rows as 'a | b | c')."""
    if el.tag != TBL:
        return _text(el)
    rows = []
    for tr in el.iter(qn("w:tr")):
        cells = [" ".join("".join(t.text or "" for t in p.iter(qn("w:t")))
                          for p in tc.iter(P)).strip()
                 for tc in tr.findall(qn("w:tc"))]
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def block_chunks(block: dict) -> list[str]:
    """Approved KB segment as retrieval passages (about target_tokens each), read from the
    source DOCX. Used only for search and for showing the LLM what is already covered;
    the proposal itself gets the exact Word XML via copy_block."""
    from rfp_sys.pipeline.chunk import est_tokens, split_long_text
    cfg = SETTINGS.chunking
    _, els = _load_source(block["doc"])
    vals, _ = token_values()
    texts = [t for t in (fill_text(_unit_text(e).strip(), vals) for e in segment_elements(els, block)) if t]
    head = block.get("unit") or ""
    out: list[str] = []
    cur: list[str] = []
    cur_t = 0

    def flush():
        nonlocal cur, cur_t
        if cur:
            body = "\n".join(cur)
            out.append(f"{head}\n{body}" if head and not body.startswith(head) else body)
        cur, cur_t = [], 0

    for t in texts:
        n = est_tokens(t)
        if n > cfg.max_tokens:
            flush()
            for piece in split_long_text(t, cfg.max_tokens, cfg.overlap_tokens):
                out.append(f"{head}\n{piece}" if head else piece)
            continue
        if cur and cur_t + n > cfg.target_tokens:
            flush()
        cur.append(t)
        cur_t += n
    flush()
    return out


BULLET_RE = re.compile(r"^\s*(?:[\uf000-\uf0ff\u2022\u25cf\u25aa\u25e6\u00b7\u2023]\s*|[-\u2013\u2014*o]\s*\t\s*|[-\u2013\u2014*]\s+)")


def _is_bold(doc, para, run) -> bool:
    """Effective bold of a run: its own setting, else its character style, else the paragraph style chain."""
    if run.bold is not None:
        return bool(run.bold)
    try:
        if run.style is not None and run.style.font.bold:
            return True
    except Exception:
        pass
    st = para.style
    while st is not None:
        if st.font.bold is not None:
            return bool(st.font.bold)
        st = st.base_style
    return False


def _para_kind(doc, el) -> tuple[str, int]:
    """('heading', level) | ('list', level) | ('body', 0) for one Word paragraph, read from its style, numbering,
    a typed bullet character, or bold-only short text (a heading written in bold 'Normal')."""
    para = docx.text.paragraph.Paragraph(el, doc)
    try:
        name = para.style.name or ""
    except Exception:
        name = ""
    text = _text(el).strip()
    m = re.match(r"Heading (\d)", name)
    if m or name == "Title":
        return "heading", int(m.group(1)) if m else 1
    pPr = el.find(qn("w:pPr"))
    numPr = pPr.find(qn("w:numPr")) if pPr is not None else None
    typed = bool(BULLET_RE.match(text))
    if numPr is not None or name.lower().startswith("list") or typed:
        lvl = 1
        mm = re.search(r"(\d)\s*$", name)
        if name.lower().startswith("list") and mm:
            lvl = int(mm.group(1))
        if numPr is not None:
            il = numPr.find(qn("w:ilvl"))
            if il is not None and il.get(qn("w:val")) not in (None, ""):
                lvl = max(lvl, int(il.get(qn("w:val"))) + 1)
        return "list", min(lvl, 3)
    runs = [r for r in para.runs if r.text.strip()]
    if runs and len(text) <= 110 and all(_is_bold(doc, para, r) for r in runs):
        return "heading", 4                       # a bold line on its own: a sub-heading
    return "body", 0


def _table_rows(tbl) -> list[list[str]]:
    """Cell texts of a table, row by row (a cell's paragraphs on separate lines); empty rows left out."""
    rows = []
    for tr in tbl.findall(qn("w:tr")):
        cells = []
        for tc in tr.findall(qn("w:tc")):
            paras = ["".join(t.text or "" for t in p.iter(qn("w:t"))).strip() for p in tc.iter(P)]
            cells.append("\n".join(x for x in paras if x))
        if any(cells):
            rows.append(cells)
    return rows


def block_items(block: dict) -> list[dict]:
    """Approved KB segment for the on-screen preview WITH its structure: [{"text", "kind", "level"}] where kind is
    'heading' | 'list' | 'body'. Same elements, same order as block_chunks / copy_block, so the page shows
    what the Word file contains. The typed bullet character of a list line is removed from the text. A typed
    bullet that follows a list line is one level deeper than it."""
    src, els = _load_source(block["doc"])
    items: list[dict] = []
    vals, _ = token_values()
    base = 0                                      # level of the last list line that was a real Word list
    for e in segment_elements(els, block):
        if e.tag == TBL:
            rows = [[fill_text(c, vals) for c in r] for r in _table_rows(e)]
            if rows:                                  # a real table on the page: row 0 is the header row
                items.append({"text": "\n".join(" | ".join(r) for r in rows), "kind": "table", "rows": rows})
            base = 0
            continue
        text = fill_text(_text(e).strip(), vals)
        if not text:
            continue
        kind, level = _para_kind(src, e)
        if kind == "list":
            typed = BULLET_RE.match(text)
            pPr = e.find(qn("w:pPr"))
            real = pPr is not None and (pPr.find(qn("w:numPr")) is not None or not typed)
            text = BULLET_RE.sub("", text, count=1).strip() or text
            if not typed or real:
                base = level
            else:
                level = min(max(base, 0) + 1, 3) if base else level
        else:
            base = 0
        items.append({"text": text, "kind": kind, **({"level": level} if level else {})})
    return items


# ------------------------------------------------------------- copy machinery
def _next_id(values) -> int:
    nums = [int(v) for v in values if str(v).isdigit()]
    return max(nums, default=0) + 1


def _clone_num(src, old_id: str, dest) -> str:
    try:
        s_num = src.part.numbering_part.element
        d_num = dest.part.numbering_part.element
    except Exception:
        return old_id
    num = next((n for n in s_num.findall(qn("w:num")) if n.get(qn("w:numId")) == old_id), None)
    if num is None:
        return old_id
    abs_id = num.find(qn("w:abstractNumId")).get(qn("w:val"))
    ab = next((a for a in s_num.findall(qn("w:abstractNum"))
               if a.get(qn("w:abstractNumId")) == abs_id), None)
    if ab is None:
        return old_id
    new_abs = str(_next_id(a.get(qn("w:abstractNumId")) for a in d_num.findall(qn("w:abstractNum"))))
    ab2 = copy.deepcopy(ab)
    ab2.set(qn("w:abstractNumId"), new_abs)
    first_num = d_num.find(qn("w:num"))
    (first_num.addprevious(ab2) if first_num is not None else d_num.append(ab2))
    new_id = str(_next_id(n.get(qn("w:numId")) for n in d_num.findall(qn("w:num"))))
    num2 = copy.deepcopy(num)
    num2.set(qn("w:numId"), new_id)
    num2.find(qn("w:abstractNumId")).set(qn("w:val"), new_abs)
    d_num.append(num2)
    return new_id


def _remap_numbering(node, src, dest, ctx) -> None:
    for n in node.iter(qn("w:numId")):
        old = n.get(qn("w:val"))
        if old in (None, "0"):
            continue
        key = (id(src), old)
        if key not in ctx["num"]:
            ctx["num"][key] = _clone_num(src, old, dest)
        n.set(qn("w:val"), ctx["num"][key])


def _style_sig(el) -> str:
    """Style definition as text, ignoring the revision id, to tell whether two styles are the same."""
    from lxml import etree
    c = copy.deepcopy(el)
    for n in c.iter(qn("w:rsid")):
        n.getparent().remove(n)
    return re.sub(r' xmlns:\w+="[^"]+"', "", etree.tostring(c).decode())


def _style_el(doc, sid: str):
    f = doc.styles.element.xpath(f'w:style[@w:styleId="{sid}"]')
    return f[0] if f else None


def _default_style_id(src, kind: str = "paragraph") -> str | None:
    for s in src.styles.element.findall(qn("w:style")):
        if s.get(qn("w:type")) == kind and s.get(qn("w:default")) == "1":
            return s.get(qn("w:styleId"))
    return None


def _copy_style(src, sid: str, dest, ctx) -> str:
    """Make style `sid` of the approved DOCX available in the proposal and return the id to use.
    Same id and same definition -> reuse. Same id but a different definition (e.g. the approved file's
    'Normal' is justified with spacing, the proposal's is blank) -> the approved definition is imported
    under its own id (kbN_<id>) so the copied text keeps the look it has in the approved file."""
    key = (id(src), sid)
    if key in ctx["smap"]:
        return ctx["smap"][key]
    found = _style_el(src, sid)
    if found is None:
        ctx["smap"][key] = sid
        return sid
    mine = _style_el(dest, sid)
    if mine is not None and _style_sig(mine) == _style_sig(found):
        ctx["smap"][key] = sid
        return sid
    if mine is None:
        new_id = sid
    else:
        ctx["sn"] = ctx.get("sn", 0) + 1
        new_id = f"kb{ctx['sn']}_{sid}"
    ctx["smap"][key] = new_id                      # set first: styles may refer to each other
    st = copy.deepcopy(found)
    st.set(qn("w:styleId"), new_id)
    if new_id != sid:
        st.attrib.pop(qn("w:default"), None)
        nm = st.find(qn("w:name"))
        if nm is not None:
            nm.set(qn("w:val"), nm.get(qn("w:val")) + f" (approved {ctx['sn']})")
        for al in st.findall(qn("w:aliases")):
            st.remove(al)
    for tag in ("w:basedOn", "w:next"):
        el = st.find(qn(tag))
        if el is not None:
            el.set(qn("w:val"), _copy_style(src, el.get(qn("w:val")), dest, ctx))
    link = st.find(qn("w:link"))
    if link is not None:
        st.remove(link)                            # linked character style: not needed
    _remap_numbering(st, src, dest, ctx)
    dest.styles.element.append(st)
    return new_id


def _remap_rels(node, src, dest, ctx) -> None:
    """Images, embedded Word objects, hyperlinks: re-create each relationship in the proposal."""
    for el in node.iter():
        for attr in list(el.attrib):
            if not attr.startswith("{" + REL_NS + "}"):
                continue
            rid = el.get(attr)
            key = (id(src), rid)
            if key not in ctx["rels"]:
                rel = src.part.rels[rid]
                if rel.is_external:
                    new = dest.part.relate_to(rel.target_ref, rel.reltype, is_external=True)
                else:
                    sp = rel.target_part
                    ctx["n"] += 1
                    name = str(sp.partname)
                    pn = PackURI(f"{name.rsplit('/', 1)[0]}/kb{ctx['n']}{Path(name).suffix}")
                    part = Part(pn, sp.content_type, sp.blob, dest.part.package)
                    new = dest.part.relate_to(part, rel.reltype)
                ctx["rels"][key] = new
            el.set(attr, ctx["rels"][key])


def _append(dest, node) -> None:
    body = dest.element.body
    sect = body.find(qn("w:sectPr"))
    (sect.addprevious(node) if sect is not None else body.append(node))



def _remap_bookmarks(node, ctx, bm_map: dict) -> None:
    """Bookmarks that come with the approved text (_Toc..., _MON_...) get ids and names of their own, so
    they never clash with the kb_<id> bookmarks or with another approved file's bookmarks."""
    names = ctx.setdefault("bmnames", set())
    for tag in ("w:bookmarkStart", "w:bookmarkEnd"):
        for b in node.iter(qn(tag)):
            old = b.get(qn("w:id"))
            if old not in bm_map:
                ctx["bm"] += 1
                bm_map[old] = str(ctx["bm"])
            b.set(qn("w:id"), bm_map[old])
            if tag == "w:bookmarkStart":
                nm = b.get(qn("w:name"))
                if nm in names:
                    nm = f"{nm}_{bm_map[old]}"
                    b.set(qn("w:name"), nm)
                names.add(nm)


def copy_block(src, els: list, dest, block_id: str, ctx: dict) -> None:
    ctx["bm"] += 1
    start = OxmlElement("w:bookmarkStart")
    start.set(qn("w:id"), str(ctx["bm"]))
    start.set(qn("w:name"), f"kb_{block_id}")
    end = OxmlElement("w:bookmarkEnd")
    end.set(qn("w:id"), str(ctx["bm"]))
    _append(dest, start)
    default_p = _default_style_id(src)
    bm_map: dict = {}
    for el in els:
        new = copy.deepcopy(el)
        for tag in ("w:pStyle", "w:rStyle", "w:tblStyle"):
            for n in new.iter(qn(tag)):
                n.set(qn("w:val"), _copy_style(src, n.get(qn("w:val")), dest, ctx))
        if default_p:                              # paragraphs with no style use the file's own Normal
            to = _copy_style(src, default_p, dest, ctx)
            for p in ([new] if new.tag == P else []) + list(new.iter(P)):
                pPr = p.find(qn("w:pPr"))
                if pPr is None:
                    pPr = OxmlElement("w:pPr")
                    p.insert(0, pPr)
                if pPr.find(qn("w:pStyle")) is None and to != "Normal":
                    ps = OxmlElement("w:pStyle")
                    ps.set(qn("w:val"), to)
                    pPr.insert(0, ps)
        _remap_numbering(new, src, dest, ctx)
        _remap_rels(new, src, dest, ctx)
        _remap_bookmarks(new, ctx, bm_map)
        if ctx.get("tok"):
            fill_element(new, ctx["tok"], ctx["missing"], ctx["fills"])
        _append(dest, new)
    _append(dest, end)


# ------------------------------------------------------------------- assemble
PH_SPLIT_RE = re.compile(r"(\[VENDOR TO CONFIRM[^\]]*\])")
EMPTY_SUB = ("[VENDOR TO CONFIRM: no approved SCS text and no RFP requirement maps to this subsection. "
             "SCS to provide the content for this subsection.]")


def add_generated(dest, paragraphs: list[dict], show_refs: bool = False) -> None:
    """Generated text goes after the approved blocks. kind 'heading' = a module name on its own bold
    line, 'list' = a bullet. [VENDOR TO CONFIRM ...] is highlighted yellow. Requirement ids / RFP pages
    are NOT printed unless show_refs (they live in proposal/ledger.csv)."""
    from docx.shared import Pt, RGBColor
    for par in paragraphs:
        kind = par.get("kind", "body")
        if kind == "list":
            try:
                p = dest.add_paragraph(style="List Bullet")
            except KeyError:
                p = dest.add_paragraph()
        else:
            p = dest.add_paragraph()
        if kind == "heading":
            p.paragraph_format.keep_with_next = True
            p.paragraph_format.space_before = Pt(10)
        for part in PH_SPLIT_RE.split(par["text"]):
            if not part:
                continue
            run = p.add_run(part)
            if kind == "heading":
                run.bold = True
                run.font.size = Pt(12)
            if part.startswith("[VENDOR TO CONFIRM"):
                run.bold = True
                run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        if show_refs and par.get("refs"):
            ref = p.add_run(f"  [{par['refs']}]")
            ref.italic = True
            ref.font.size = Pt(8)
            ref.font.color.rgb = RGBColor(0x80, 0x80, 0x80)


def assemble(out_path: Path, blocks: list[dict] | None = None,
             generated: dict[str, list[dict]] | None = None, corpus: str = "",
             include_all: bool = False, show_refs: bool = False, fill_pages: bool = True) -> dict:
    """The proposal skeleton: title block, TOC, structure headings, approved segments chosen by the
    rules (word for word), generated paragraphs, placeholders. Returns a result dict:
    warnings, placed (what was copied, for verify), skipped (not used, with reason), empty."""
    from rfp_sys.proposal import docx_tools as T
    structure = load_structure()
    generated = generated or {}
    included, skipped = select_blocks(blocks, corpus, include_all)
    dest = docx.Document()
    for e in list(dest.element.body):
        if e.tag in (P, TBL):
            dest.element.body.remove(e)
    T.setup_styles(dest)
    vendor = structure.get("vendor_full") or structure.get("vendor_name", "")
    T.add_title_block(dest, structure.get("proposal_title", "Technical Proposal"),
                      structure.get("project_title", ""), vendor)
    T.add_toc(dest, _toc_entries(structure))
    vals, missing = token_values()
    ctx = {"bm": 0, "n": 0, "rels": {}, "num": {}, "smap": {}, "sn": 0, "tok": vals, "missing": missing}
    token_fills: list[dict] = []
    sources: dict[str, tuple] = {}
    warnings: list[str] = []
    placed: list[dict] = []
    empty: list[str] = []

    def put(target_id: str, position: str) -> int:
        n = 0
        for b in included:
            if b["target"] != target_id or b.get("position", "start") != position:
                continue
            if b["doc"] not in sources:
                sources[b["doc"]] = _load_source(b["doc"])
            src, els = sources[b["doc"]]
            if _hash(els[b["start"]:b["end"]]) != b["hash"]:
                warnings.append(f"{b['id']} ({b['doc']} / {b['unit']}): source changed since "
                                "kb_map.json was built - run 'cli.py kb' again; block skipped")
                continue
            part = segment_elements(els, b)
            ctx["fills"] = Counter()
            copy_block(src, part, dest, b["id"], ctx)
            token_fills.extend({"id": b["id"], "doc": b["doc"], "token": "{" + k + "}", "value": vals[k], "count": n}
                               for k, n in sorted(ctx["fills"].items()))
            placed.append({"id": b["id"], "doc": b["doc"], "unit": b["unit"], "target": b["target"],
                           "category": b["category"], "hash": _hash(part, vals), "stats": _stats(part),
                           "rows_skipped": b.get("rows_skipped", []), "why": b["why"]})
            n += 1
        return n

    placeholder = {"text": "", "refs": ""}
    for s in structure["sections"]:
        dest.add_heading(f"{s['id']}. {s['title']}", level=1)
        put(s["id"], "start")
        if s.get("manual"):
            add_generated(dest, [{"text": s.get("placeholder") or (
                "[VENDOR TO CONFIRM: Design samples (user-interface mock-ups / screen designs) have not "
                "been supplied. SCS to insert approved design samples for this solution here.]")}])
            continue
        for sub in s["subsections"]:
            dest.add_heading(f"{sub['id']} {sub['title']}", level=2)
            n_kb = put(sub["id"], "start")
            gen = generated.get(sub["id"], [])
            if gen:
                add_generated(dest, gen, show_refs)
            n_kb += put(sub["id"], "end")
            if not gen and not n_kb:
                add_generated(dest, [{**placeholder, "text": EMPTY_SUB}])
                empty.append(sub["id"])
    for k in sorted(missing):
        n = sum(f["count"] for f in token_fills if f["token"] == "{" + k + "}")
        if n and not include_all:
            warnings.append(f"{TOKEN_LABEL[k]} is not known for this job: {n} place(s) in approved text were "
                            f"written as [VENDOR TO CONFIRM: {TOKEN_LABEL[k]} ...]")
    T.add_footer(dest, f"{structure.get('proposal_title', 'Technical Proposal')} - "
                       f"{structure.get('project_title', '')}")
    T.update_fields_on_open(dest)
    dest.save(out_path)
    filled = 0
    if fill_pages:
        try:
            filled = T.fill_toc_pages(Path(out_path))
        except Exception as e:                                  # soffice missing etc.: Word updates the TOC
            warnings.append(f"TOC page numbers not pre-filled ({str(e)[:80]}); Word fills them in when you "
                            "open the file and answer Yes to 'update fields'")
    return {"warnings": warnings, "placed": placed, "empty": empty, "toc_pages_filled": filled,
            "token_fills": token_fills,
            "skipped": [{"id": b["id"], "target": b["target"], "unit": b["unit"], "why": b["why"],
                         "preview": b["preview"], "note": b.get("note", "")} for b in skipped]}


def _toc_entries(structure: dict) -> list[tuple[int, str]]:
    out = []
    for s in structure["sections"]:
        out.append((1, f"{s['id']}. {s['title']}"))
        out += [(2, f"{x['id']} {x['title']}") for x in s["subsections"]]
    return out


# --------------------------------------------------------------------- verify
def verify(out_path: Path, placed: list[dict] | None = None) -> list[dict]:
    """For each segment placed in the proposal: is it there, with identical text and content counts
    as in the source DOCX?"""
    doc = docx.Document(out_path)
    body = list(doc.element.body)
    res = []
    for b in placed or []:
        name = f"kb_{b['id']}"
        i = next((k for k, e in enumerate(body) if e.tag == qn("w:bookmarkStart")
                  and e.get(qn("w:name")) == name), None)
        if i is None:
            res.append({"id": b["id"], "doc": b["doc"], "unit": b["unit"], "status": "missing"})
            continue
        bid = body[i].get(qn("w:id"))
        j = next((k for k in range(i + 1, len(body)) if body[k].tag == qn("w:bookmarkEnd")
                  and body[k].get(qn("w:id")) == bid), len(body))
        got = [e for e in body[i + 1:j] if e.tag in (P, TBL)]
        problems = []
        if _hash(got) != b["hash"]:
            problems.append("text differs")
        if _stats(got) != b["stats"]:
            problems.append(f"content counts differ {_stats(got)} vs {b['stats']}")
        res.append({"id": b["id"], "doc": b["doc"], "unit": b["unit"], "target": b["target"],
                    "status": "modified" if problems else "ok", "problems": problems})
    return res


# ------------------------------------------------------------ paragraph-level CSV
def _doc_code(name: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z]+", Path(name).stem) if w.lower() not in ("and", "of")]
    return (words[0][:3] if len(words) == 1 else "".join(w[0] for w in words)).upper()


def export_csv(blocks: list[dict] | None = None) -> Path:
    """data/knowledge_base/kb_paragraph_map.csv: one row per approved paragraph / table row with its
    ID, text, source document, original heading, recommended subsection, category, conditions and
    whether you must confirm it."""
    import csv
    blocks = blocks if blocks is not None else load_map()
    out = Path(SETTINGS.kb_dir) / "kb_paragraph_map.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["paragraph_id", "text", "source_document", "original_heading", "subsection",
                    "category", "conditions_for_inclusion", "user_confirmation_required", "confirmed",
                    "segment", "note"])
        for b in blocks:
            _, els = _load_source(b["doc"])
            code = ("S" + b["target"]) if b.get("kind") == "section" else _doc_code(b["doc"])
            cond = ("RFP mentions any of: " + ", ".join(b["when"])) if b["category"] == "conditional" else "always"
            for k, e in enumerate(els[b["start"]:b["end"]]):
                idx = b["start"] + k
                if e.tag == TBL:
                    for r, tr in enumerate(_rows(e)):
                        label = _row_text(tr)
                        rule = next((x for x in b.get("table_rows", []) if r and re.search(x["row_match"], label)), None)
                        cells = " | ".join(" ".join("".join(t.text or "" for t in p.iter(qn("w:t")))
                                                    for p in tc.iter(P)).strip() for tc in tr.findall(qn("w:tc")))
                        rc = rule or b
                        rcond = ("RFP mentions any of: " + ", ".join(rc.get("when", []))
                                 if rc.get("category") == "conditional" else "always")
                        w.writerow([f"{code}-{idx:03d}-R{r:02d}", cells, b["doc"], b["unit"], b["target"],
                                    rc.get("category", b["category"]), rcond if rule else cond,
                                    "YES" if rc.get("confirm") else "no",
                                    ("yes" if rc.get("confirmed") else "NO") if rc.get("confirm") else "",
                                    b["id"], rc.get("note", "")])
                    continue
                text = _text(e).strip()
                if not text and not _n_drawings(e):
                    continue
                w.writerow([f"{code}-{idx:03d}", text or "[image / embedded object]", b["doc"], b["unit"],
                            b["target"], b["category"], cond, "YES" if b["confirm"] else "no",
                            ("yes" if b["confirmed"] else "NO") if b["confirm"] else "", b["id"],
                            b.get("note", "")])
    return out


# ------------------------------------------------------------------------ CLI
def run_cli(force: bool = False, preview: bool = False) -> int:
    blocks = build_map(force)
    if not blocks:
        print(f"No .docx files found in {SETTINGS.kb_dir}")
        return 1
    print(f"{len(blocks)} KB segments -> {map_path()}\n")
    for b in blocks:
        st = b["stats"]
        flag = "CONFIRM" if b["confirm"] and not b["confirmed"] else ("cond" if b["category"] == "conditional" else "fixed")
        print(f"  {b['id']}  {(b['target'] or '??? UNMAPPED'):<5} {flag:<8} {b['doc'][:26]:<26} "
              f"{b['preview'][:40]:<40} {st['paragraphs']}p {st['tables']}t {st['drawings']}img")
    unmapped = [b for b in blocks if not b["target"]]
    if unmapped:
        print(f"\n{len(unmapped)} segment(s) have no target: set \"target\" for their unit in kb_rules.yaml.")
    for w in map_warnings():
        print("  WARNING:", w)
    for n in map_notes():
        print("  note:", n)
    csv_path = export_csv(blocks)
    print(f"\nParagraph-level mapping: {csv_path}")
    if preview:
        out = Path(SETTINGS.kb_dir) / "kb_preview.docx"
        res = assemble(out, blocks, include_all=True, fill_pages=False)
        chk = verify(out, res["placed"])
        bad = [r for r in chk if r["status"] != "ok"]
        print(f"Preview written (every segment, conditions ignored): {out}\n"
              f"Verified {len(chk)} segments: {len(chk) - len(bad)} identical, {len(bad)} problems")
        for w in res["warnings"]:
            print("  WARNING:", w)
        for r in bad:
            print(f"  {r['status'].upper()}: {r['id']} {r['unit']}: {'; '.join(r.get('problems', []))}")
        return 1 if bad or res["warnings"] else 0
    return 1 if map_warnings() else 0