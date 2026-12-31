"""Phase 2 - RFP ingestion (PDF).

Reads the RFP with PyMuPDF and produces, inside the job folder:

    parsed/elements.jsonl   ordered headings / paragraphs / tables, each with
                            page number, section path and bounding box
    parsed/tables.jsonl     every table as rows + markdown (for requirement tables)
    parsed/structure.json   heading outline with page numbers
    parsed/ingest_report.json  page count, warnings (empty pages, no headings...)

Nothing is summarised or dropped except repeated headers/footers and bare page
numbers, so exact values (IDs, figures, standards) are preserved.
"""
from __future__ import annotations

import json
import re
import statistics
from collections import Counter

import pymupdf

MARGIN_FRAC = 0.08            # top/bottom 8% of the page = header/footer zone
REPEAT_FRAC = 0.40            # line repeated on >=40% of pages -> header/footer
PAGE_NUM_RE = re.compile(r"^(page\s*)?\d+(\s*(of|/)\s*\d+)?$", re.I)
# "A. Introduction", "1. Scope of Bids", "1.1 Definitions" (short title-like lines only)
NUM_HEADING_RE = re.compile(
    r"^(?:([A-Z])\.|(\d{1,2}(?:\.\d{1,2}){0,3})\.?)\s+[A-Z](?:[^.!?;]|(?<=\d)\.(?=\d))*$")   # "1)" / "(a)" are list items
# a line that starts a new clause / list item: "1.", "1.1.", "(a)", "(ii)", "a)", bullets
CLAUSE_START_RE = re.compile(
    r"^(?:(?:\d{1,2}(?:\.\d{1,2})*[.)]|\d{1,2}(?:\.\d{1,2})+|\([a-z]{1,3}\)|[a-z][.)]|[•▪●◦○\-–])\s"
    r"|[•▪●◦○](?=\S))")
GLUED_NUM_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2})+(?=[A-Z])|\d{1,2}(?=[A-Z][a-z]|[A-Z]{2,}-[A-Z]))")
# "1.1Overview", "2AI-Enabled", "3Procurement"  (but NOT "2FA", "10MB", "3G")
TOC_ENTRY_RE = re.compile(r"(?:\.{3,}\s*\d*|\s\d{1,3})$|^\d{1,3}$")   # "Scope of Work ..... 42" / bare "42"
_WRAP_TAIL = frozenset("""
of and or the a an to for in on at by with from into onto as is are was were
be been being that which who whom whose this these those it its their there
""".split())
MODAL_RE = re.compile(r"\b(shall|may|must|will|is|are)\b")
TOC_RE = re.compile(r"^(table of contents|contents|list of (tables|figures))$", re.I)


def _numbered_level(text: str) -> int | None:
    m = NUM_HEADING_RE.match(text)
    if not m or len(text) > 70 or len(text.split()) > 9:
        return None
    if m.group(1):                       # "A. Introduction"
        return 2
    words = text.split()
    if "." not in words[0] and (len(words) < 5 or words[-1].isdigit()):
        return None                      # table row, not a heading
    if "." in m.group(2):
        # "14.3. Procuring agency shall ... to allow" is a wrapped clause, not a heading:
        # real sub-headings end in a capitalised word.
        c = re.sub(r"^\W+", "", text.split()[-1])[:1]       # "(Technical)" -> "T"
        if c and not (c.isupper() or c.isdigit()):
            return None
    return min(m.group(2).count(".") + 3, 5)   # "1." -> 3, "1.1" -> 4, "1.1.1" -> 5


# ----------------------------------------------------------------- helpers
def _norm_for_repeat(text: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", text.strip().lower()))


def _is_bold(span: dict) -> bool:
    return bool(span["flags"] & 16) or "bold" in span["font"].lower()


def _table_to_markdown(rows: list[list]) -> str:
    rows = [[(c or "").replace("\n", " ").replace("|", "\\|").strip() for c in r] for r in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _inside(bbox, tbox) -> bool:
    """True if the centre of bbox lies inside the table box."""
    cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    return tbox[0] <= cx <= tbox[2] and tbox[1] <= cy <= tbox[3]


_GLUE_WORDS = frozenset("""
a an the of to in on at by for from with without into onto as is are was were be been
being shall must may should will would can could has have had do does did not no nor
and or but if when where which who whom whose that this these those it its their there
then than so such all any each every per via under over after before during between
part bid bids bidding document documents agency procuring contractor vendor bidder
""".split())

# Ordinary words that merely LOOK like "function word + word". Never split these.
_KEEP_WORDS = frozenset("""
within without into onto upon also than that this their there these those been does however
therefore thereof thereby therein thereto thereafter thereunder herein hereby hereof hereto
hereafter hereunder whereas wherein whereby whereof whatever whenever wherever whichever
whoever although though another anyone anything anyway anywhere everyone everything
everywhere someone something sometimes somewhere nothing nowhere online offline income
inside outside input output onset overall overview oversee overhead overtime overdue
forward forth forthwith because before behind beyond between otherwise nonetheless
notwithstanding moreover whereupon aforesaid afterwards underway understand undertake
undertaking undertaken underlying underline thereon fortnight inform information
instance instead intend intent interest internal internet interface integrate integrity
involve issue island isolate assure assume assist assign associate atmosphere attach
attend attest auditor atleast ontime
""".split())

# Standalone words of the CURRENT document (set once per ingest by _set_vocab).
# Glue repair needs this: without it nothing can be told apart from a real word.
_VOCAB: Counter = Counter()
_HYPHENATED: set[str] = set()
_BIGRAMS: set[tuple[str, str]] = set()      # adjacent word pairs seen in the document


def _set_vocab(pages: list[dict]) -> None:
    global _VOCAB, _HYPHENATED, _BIGRAMS
    c: Counter = Counter()
    hy: set[str] = set()
    bi: set[tuple[str, str]] = set()
    for p in pages:
        for ln in p["lines"]:
            t = ln["text"].lower()
            c.update(re.findall(r"(?<![a-z-])[a-z]{2,}(?![a-z-])", t))
            hy.update(re.findall(r"[a-z]+(?:-[a-z]+)+", t))
            toks = re.findall(r"[a-z]+", t)
            bi.update(zip(toks, toks[1:]))
    _VOCAB, _HYPHENATED, _BIGRAMS = c, hy, bi


_NESTED_PAREN_RE = re.compile(
    r"\(\s*([^()]+?)\s*\(\s*\1\s*\(\s*([A-Z][A-Z0-9&.\-]{1,15})\s*\)\s*\)\s*\)"
)


def _collapse_nested_parens(text: str) -> str:
    """'X (X (CDNS))' -> 'X (CDNS)'; '(X (X (CDNS)))' -> '(X (CDNS))'."""
    prev = None
    while prev != text:
        prev = text
        text = re.sub(
            r"\b([A-Z][A-Za-z0-9&.,'’\- ]{2,120}?)\s*\(\s*"
            r"(?:\1\s*)?\(\s*([A-Z][A-Z0-9&.\-]{1,15})\s*\)\s*\)",
            r"\1 (\2)", text)
        text = _NESTED_PAREN_RE.sub(r"(\1 (\2))", text)
    return text


def _glued_split(word: str) -> int | None:
    """Index where a glued token ('itsbid', 'Agencyis', 'inthe', 'thatsuffice') should be split,
    or None. Conservative on purpose: the token must be rare in this document, one half must be
    a function word, the other half must occur on its own elsewhere, AND the two halves must appear
    next to each other somewhere in the document ('in accordance'): 'incomplete' / 'Domain' stay.
    Ordinary words ('that', 'this', 'within', 'been', 'into') are never touched."""
    wl = word.lower()
    if len(wl) < 5 or not _VOCAB or wl in _KEEP_WORDS or wl in _GLUE_WORDS:
        return None
    f_word = _VOCAB.get(wl, 0)
    best, best_score = None, 0
    for i in range(2, len(wl) - 1):
        h, t = wl[:i], wl[i:]
        h_glue, t_glue = h in _GLUE_WORDS, t in _GLUE_WORDS
        if not (h_glue or t_glue):
            continue
        fh, ft = _VOCAB.get(h, 0), _VOCAB.get(t, 0)
        other_ok = (ft >= 2 and len(t) >= 3) if h_glue and not t_glue else \
                   (fh >= 2 and len(h) >= 3) if t_glue and not h_glue else (fh >= 2 and ft >= 2)
        if not other_ok or (h, t) not in _BIGRAMS:   # the split form must occur elsewhere ("in accordance")
            continue
        score = min(fh, ft)
        if f_word <= max(1, score // 10) and score > best_score:
            best, best_score = i, score
    return best


def _repair_glued_words(text: str) -> str:
    def fix(m: re.Match) -> str:
        i = _glued_split(m.group(0))
        return f"{m.group(0)[:i]} {m.group(0)[i:]}" if i else m.group(0)
    return re.sub(r"\b[A-Za-z]{5,}\b", fix, text)


def _dehyphenate(text: str) -> str:
    """Join words broken at a line end ('manage-\\nment') but keep real compounds
    ('role-\\nbased', 'e-\\nbidding') when the document shows them hyphenated or the join is no word."""
    def fix(m: re.Match) -> str:
        left, right = m.group(1), m.group(2)
        hyph, joined = f"{left}-{right}".lower(), (left + right).lower()
        if hyph in _HYPHENATED:
            return f"{left}-{right}"
        if _VOCAB.get(joined, 0) >= 1:
            return left + right
        if len(left) <= 2:                       # 'e-bidding', 'x-ray'
            return f"{left}-{right}"
        return left + right
    return re.sub(r"(\w+)-[ \t]*\n\s*([a-z]+)", fix, text)


# Known errors of this document family, fixed wherever they occur (idempotent).
_FIXES: list[tuple[re.Pattern, object]] = [
    # misspelling in the source document ("Fraudualent", "Fraudaulent")
    (re.compile(r"\bFraud(?:ua|au)lent\b", re.I), lambda m: "Fraudulent" if m.group(0)[0].isupper() else "fraudulent"),
    # "before Dead deadline" -> "before Deadline"
    (re.compile(r"\bDead deadline\b"), "Deadline"),
    # glued words: a lower-case function word fused to a Capitalised word ("andLack", "ofAnnex")
    (re.compile(r"(?<![/@._#:\-])\b(and|or|of|the|for|to|in|on|at|by|with|from)([A-Z][a-z]{2,})\b"), r"\1 \2"),
    # quote characters that came out as "<" and "=":  (<PBG=) -> (PBG)   <CDNS, Islamabad= -> “CDNS, Islamabad”
    (re.compile(r"\(<([^<>=()\n]{1,40})=\)"), r"(\1)"),
    (re.compile(r"<([^<>=\n]{1,60}?)="), "“\\1”"),
    # "5. Annex- Procurement ..." : the annex number is missing; it is the list number in front of it
    (re.compile(r"(?<![\w.])(\d{1,2})\.\s+Annex-\s+(?=[A-Z])"), r"\1. Annex-\1 "),
]


def _fix_known_errors(text: str) -> str:
    for rx, repl in _FIXES:
        text = rx.sub(repl, text)
    return text


def _clean_text(text: str) -> str:
    text = text.replace("\u00a0", " ")
    text = _dehyphenate(text)
    text = re.sub(r"\s*\n\s*", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = _collapse_nested_parens(text)             # after the join, so it also works across line breaks
    text = _repair_glued_words(text)
    text = re.sub(r"\s+([,;:])", r"\1", text)
    text = re.sub(r"\s+\.(?=\s|$)", ".", text)       # not ' .pdf' / ' .NET'
    text = re.sub(r"([,;:])(?=[A-Za-z])", r"\1 ", text)
    return _fix_known_errors(text).strip()


# ------------------------------------------------------------- pass 1: scan
def _cell_text(page, cell) -> str:
    """Words of one table cell, grouped into visual lines (3 pt tolerance) and read left to right."""
    words = sorted(page.get_text("words", clip=pymupdf.Rect(cell)), key=lambda w: (w[1], w[0]))
    lines: list[list] = []
    for w in words:
        if lines and abs(w[1] - lines[-1][0][1]) <= 3.0:
            lines[-1].append(w)
        else:
            lines.append([w])
    return " ".join(" ".join(w[4] for w in sorted(ln, key=lambda w: w[0])) for ln in lines)


def _extract_rows(page, table) -> list[list]:
    try:
        rows = [["" if c is None else _cell_text(page, c) for c in r.cells] for r in table.rows]
        return _split_trailing_number(rows)
    except Exception:
        return _split_trailing_number([[c or "" for c in r] for r in table.extract()])


def _split_trailing_number(rows: list[list]) -> list[list]:
    """'... Systems72 | ' -> '... Systems | 72' (a page number glued to the last word of a TOC-like row).
    Only when the digits touch a lowercase letter / ')' and are at most 3 long, so real figures
    ('PKR 1800000', 'HTTP2', 'ISO27001') are never cut."""
    for r in rows:
        if len(r) >= 2 and (r[-1] or "").strip() == "":
            m = re.match(r"^(.*?[a-z)])(\d{1,3})$", (r[-2] or "").strip())
            if m and len(m.group(1)) > 20:
                r[-2], r[-1] = m.group(1).rstrip(), m.group(2)
    return rows


def _scan_page(page: "pymupdf.Page") -> dict:
    """Extract lines (outside tables) and tables for one page."""
    tables, table_boxes = [], []
    try:
        for t in page.find_tables().tables:
            rows = _extract_rows(page, t)
            md = _table_to_markdown(rows)
            if md:
                tables.append({"bbox": tuple(t.bbox), "rows": rows, "markdown": md})
                table_boxes.append(tuple(t.bbox))
    except Exception:  # find_tables can fail on odd pages; fall back to plain text
        pass

    lines = []
    data = page.get_text("dict", sort=True)
    for bi, block in enumerate(data["blocks"]):
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            bbox = line["bbox"]
            if any(_inside(bbox, tb) for tb in table_boxes):
                continue
            lines.append({
                "text": "".join(s["text"] for s in spans).strip(),
                "size": round(max(s["size"] for s in spans), 1),
                "bold": all(_is_bold(s) for s in spans),
                "bbox": tuple(round(v, 1) for v in bbox),
                "block": bi,
            })
    return {"lines": _merge_fragments(lines), "tables": tables, "height": page.rect.height}


def _merge_fragments(lines: list[dict]) -> list[dict]:
    """Word-exported PDFs often split one visual line into pieces: a list label
    ('1)', a bullet glyph) and its text come out as separate 'lines'. Join pieces
    that sit on the same baseline and are close together."""
    lines = sorted(lines, key=lambda l: l["bbox"][1])
    clusters: list[list[dict]] = []
    for ln in lines:
        if clusters and ln["bbox"][1] - clusters[-1][0]["bbox"][1] <= 2.5:
            clusters[-1].append(ln)
        else:
            clusters.append([ln])
    out: list[dict] = []
    for cl in clusters:
        cl.sort(key=lambda l: l["bbox"][0])
        cur = cl[0]
        for ln in cl[1:]:
            if ln["bbox"][0] - cur["bbox"][2] < 60:      # same line, not another column
                b1, b2 = cur["bbox"], ln["bbox"]
                cur = {"text": cur["text"] + " " + ln["text"],
                       "size": max(cur["size"], ln["size"]),
                       "bold": cur["bold"] and ln["bold"],
                       "bbox": (min(b1[0], b2[0]), min(b1[1], b2[1]),
                                max(b1[2], b2[2]), max(b1[3], b2[3])),
                       "block": cur["block"]}
            else:
                out.append(cur)
                cur = ln
        out.append(cur)
    for ln in out:
        ln["text"] = GLUED_NUM_RE.sub(r"\1 ", ln["text"])
    return out


# ------------------------------------------------------- header/footer drop
def _find_repeated(pages: list[dict]) -> set[str]:
    if len(pages) < 4:
        return set()
    counts: Counter = Counter()
    for p in pages:
        h = p["height"]
        seen = set()
        for ln in p["lines"]:
            y0, y1 = ln["bbox"][1], ln["bbox"][3]
            if y1 < h * MARGIN_FRAC or y0 > h * (1 - MARGIN_FRAC):
                seen.add(_norm_for_repeat(ln["text"]))
        counts.update(seen)
    return {t for t, c in counts.items() if c >= len(pages) * REPEAT_FRAC}


def _strip_margins(pages: list[dict]) -> int:
    repeated = _find_repeated(pages)
    removed = 0
    for p in pages:
        h, kept = p["height"], []
        for ln in p["lines"]:
            in_margin = ln["bbox"][3] < h * MARGIN_FRAC or ln["bbox"][1] > h * (1 - MARGIN_FRAC)
            if in_margin and (PAGE_NUM_RE.match(ln["text"].strip())
                              or _norm_for_repeat(ln["text"]) in repeated):
                removed += 1
                continue
            kept.append(ln)
        p["lines"] = kept
    return removed


# --------------------------------------------------------- heading detection
def _body_size(pages: list[dict]) -> float:
    c: Counter = Counter()
    for p in pages:
        for ln in p["lines"]:
            c[ln["size"]] += len(ln["text"])
    return c.most_common(1)[0][0] if c else 11.0


def _heading_levels(pages: list[dict], body: float) -> dict[float, int]:
    """Larger font -> higher level (1 = biggest). Only sizes clearly above body."""
    # ignore the cover page (one-off big fonts) and sizes used on fewer than 3 lines
    c = Counter(ln["size"] for p in pages[1:] for ln in p["lines"]
                if ln["size"] >= body + 1.0 and len(ln["text"]) <= 150)
    sizes = sorted((s for s, n in c.items() if n >= 3), reverse=True)
    return {s: i + 1 for i, s in enumerate(sizes[:3])}


def _heading_level(ln: dict, body: float, size_levels: dict[float, int]) -> int | None:
    text = ln["text"].strip()
    if not text:
        return None
    if TOC_RE.match(text):
        return 1

    # (a) numbered heading, strict: _numbered_level returns None for >9 words
    num = _numbered_level(text)
    if num:
        return num

    m = NUM_HEADING_RE.match(text)
    words = text.split()
    first = words[0]
    last_lower = words[-1].lower()

    # (b) numbered + bold/large rescue, but never for a wrapped clause
    if (m and m.group(2) and "." in first and len(text) <= 90
            and (ln["bold"] or ln["size"] >= body + 2)
            and not MODAL_RE.search(text)
            and last_lower not in _WRAP_TAIL):
        return min(m.group(2).count(".") + 3, 5)

    # (c) numbered + bold, longer titles (clauses 21, 22), still guarded
    if (m and m.group(2) and "." in first
            and ln["bold"] and len(text) <= 120 and len(words) <= 14
            and not MODAL_RE.search(text)
            and last_lower not in _WRAP_TAIL):
        return min(m.group(2).count(".") + 3, 5)

    # (d) sentence-like or wrapped: never a heading
    if len(text) > 150 or text.endswith((".", ";", ",")) or last_lower in _WRAP_TAIL:
        return None

    # (e) font-size fallback is now the LAST resort
    return size_levels.get(ln["size"])


def _new_paragraph(prev: dict, cur: dict, pitch: float) -> bool:
    """Start a new paragraph on a clause number / bullet, or on a bigger vertical gap."""
    if CLAUSE_START_RE.match(cur["text"]):
        return True
    if pitch:
        return cur["bbox"][1] - prev["bbox"][1] > pitch * 1.3
    return prev["block"] != cur["block"]


def _join_page_breaks(elements: list[dict]) -> list[dict]:
    """A sentence cut by a page break ('... of a' | 'bid:') is one paragraph."""
    out: list[dict] = []
    for el in elements:
        prev = out[-1] if out else None
        if (prev and el["type"] == prev["type"] == "paragraph"
                and el["page"] == prev.get("page_end", prev["page"]) + 1
                and el["section_path"] == prev["section_path"]
                and not prev["text"].rstrip().endswith((".", ":", ";", "?", "!", ")"))
                and not CLAUSE_START_RE.match(el["text"])
                and (el["text"][:1].islower() or prev["text"].rstrip().endswith(",")
                     or prev["text"].split()[-1].lower() in _WRAP_TAIL)):
            prev["text"] += " " + el["text"]
            prev["page_end"] = el["page"]
            continue
        out.append(el)
    return out


def _join_heading_fragments(elements: list[dict]) -> list[dict]:
    """A heading wrapped across two visual lines on the same page leaves its tail as
    a short lowercase paragraph. Append it to the heading."""
    out: list[dict] = []
    for el in elements:
        prev = out[-1] if out else None
        if (prev and prev["type"] == "heading" and el["type"] == "paragraph"
                and el["page"] == prev["page"]
                and el["section_path"] == prev["section_path"]
                and el["text"][:1].islower() and len(el["text"].split()) <= 8
                and el["bbox"][1] - prev["bbox"][3] < 6
                and not CLAUSE_START_RE.match(el["text"])):
            prev["text"] += " " + el["text"]
            continue
        out.append(el)
    return out


# ------------------------------------------------------------ element build
def _build_elements(pages: list[dict]) -> list[dict]:
    body = _body_size(pages)
    size_levels = _heading_levels(pages, body)
    elements: list[dict] = []
    stack: list[tuple[int, str]] = []       # (level, heading text)
    in_toc = False                           # inside "Table of Contents" -> kind "toc"
    toc_page = None

    def section_path() -> list[str]:
        return [t for _, t in stack]

    def add(kind, page_no, text, bbox, level=None, extra=None):
        if in_toc and kind in ("paragraph", "table"):
            kind = "toc"
        el = {"element_id": f"p{page_no:04d}-e{len(elements):04d}", "type": kind,
              "page": page_no, "text": text, "bbox": bbox,
              "section_path": section_path()}
        if level:
            el["level"] = level
        if extra:
            el.update(extra)
        elements.append(el)

    for page_no, p in enumerate(pages, start=1):
        if in_toc and toc_page is not None and page_no > toc_page:
            texts = [ln["text"].strip() for ln in p["lines"]]
            like = sum(1 for t in texts if TOC_ENTRY_RE.search(t))
            for tb in p["tables"]:                           # a TOC page can consist of a table only
                texts += [""] * len(tb["rows"])
                like += sum(1 for r in tb["rows"] if r and re.fullmatch(r"\d{1,3}", (r[-1] or "").strip()))
            if not texts or like / len(texts) < 0.35:        # no longer a contents page
                in_toc = False
                while stack and TOC_RE.match(stack[-1][1]):
                    stack.pop()
        items = [("line", ln["bbox"][1], ln) for ln in p["lines"]]
        items += [("table", t["bbox"][1], t) for t in p["tables"]]
        items.sort(key=lambda x: x[1])

        # typical line pitch on this page (double-spaced PDFs: paragraph gap > pitch)
        ys = [it[1] for it in items if it[0] == "line"]
        diffs = [round(b - a) for a, b in zip(ys, ys[1:]) if 5 < b - a < 45]
        pitch = Counter(diffs).most_common(1)[0][0] if diffs else 0

        para: list[dict] = []

        def flush():
            if para:
                text = _clean_text("\n".join(l["text"] for l in para))
                if text:
                    add("paragraph", page_no, text, para[0]["bbox"])
                para.clear()

        pending_heading: dict | None = None

        def flush_heading():
            nonlocal pending_heading, in_toc, toc_page
            if pending_heading:
                h = pending_heading
                text = _clean_text(" ".join(h["texts"]))
                if stack and TOC_RE.match(stack[-1][1]):
                    stack.pop()                      # TOC is never a parent section
                while stack and stack[-1][0] >= h["level"]:
                    stack.pop()
                stack.append((h["level"], text))
                if TOC_RE.match(text):
                    in_toc = True
                    toc_page = page_no
                else:
                    in_toc = False
                add("heading", page_no, text, (h["bbox"][0], h["bbox"][1], h["bbox"][2], h["y1"]), level=h["level"])
                pending_heading = None

        for kind, _, obj in items:
            if pending_heading and TOC_RE.match(pending_heading["texts"][0].strip()):
                flush_heading()                      # sets in_toc BEFORE the first TOC entry is classified
            if kind == "table":
                flush_heading(); flush()
                add("table", page_no, obj["markdown"], obj["bbox"],
                    extra={"n_rows": len(obj["rows"])})
                continue
            level = None if in_toc else _heading_level(obj, body, size_levels)   # TOC entries are never headings
            if level:
                flush()
                if pending_heading and pending_heading["size"] == obj["size"] \
                        and _numbered_level(obj["text"]) is None \
                        and obj["bbox"][1] - pending_heading["y1"] < 6:
                    pending_heading["texts"].append(obj["text"])   # wrapped heading line
                    pending_heading["y1"] = obj["bbox"][3]
                else:
                    flush_heading()
                    pending_heading = {"level": level, "size": obj["size"],
                                       "texts": [obj["text"]], "bbox": obj["bbox"],
                                       "y1": obj["bbox"][3]}
            else:
                flush_heading()
                if para and _new_paragraph(para[-1], obj, pitch):
                    flush()
                para.append(obj)
        flush_heading(); flush()
    return _join_heading_fragments(_join_page_breaks(elements))


# ------------------------------------------------- post-processing: structure repairs
# Everything below works on the finished element list (type, page, text, bbox, level) and is
# driven by geometry and wording, never by element ids. Each repair is logged and written to
# parsed/corrections_report.json so it can be audited. A repair only fires on a clear signal.
_BULLET_RE = re.compile(r"^[•▪●◦○\-–]\s")
_SEE_FORM_RE = re.compile(r"See Form[^:]*:\s*(.+?)\s*\(page number:\s*(\d+)\)")
_FOOTER_RE = re.compile(r"Page\s+(\d+)\s+of\s+(\d+)", re.I)


def _last_word(text: str) -> str:
    w = re.sub(r"\W+$", "", text.strip()).split()
    return w[-1].lower() if w else ""


def _height(e: dict) -> float:
    return e["bbox"][3] - e["bbox"][1]


def _assign_section_paths(els: list[dict]) -> None:
    """Rebuild section_path of every element from the heading sequence (same rule as _build_elements:
    the TOC heading is never a parent; a heading closes all headings of the same or a deeper level)."""
    stack: list[tuple[int, str]] = []
    for e in els:
        if stack and TOC_RE.match(stack[-1][1]) and e["type"] not in ("toc", "heading"):
            stack.pop()                                   # body text after the contents is not "inside" it
        if e["type"] == "heading":
            if stack and TOC_RE.match(stack[-1][1]):
                stack.pop()
            while stack and stack[-1][0] >= e["level"]:
                stack.pop()
            stack.append((e["level"], e["text"]))
        e["section_path"] = [t for _, t in stack]


def _common_prefix(lists: list[list[str]]) -> list[str]:
    out: list[str] = []
    for col in zip(*lists):
        if len(set(col)) != 1:
            break
        out.append(col[0])
    return out


def _fix_wrapped_cells(els: list[dict], log: list[dict]) -> None:
    """Table rows whose first cell wraps onto a second line: the extractor glued that second line into
    the neighbouring paragraph of the SAME row, so the heading looks truncated. Signal: a paragraph
    right after a heading, on the same row, to the right of it, in a group of >= 2 such paragraphs that
    share a template. The words that differ from the template are the heading's missing tail."""
    suspects = []
    for i, e in enumerate(els[:-1]):
        n = els[i + 1]
        if (e["type"] == "heading" and n["type"] == "paragraph" and n["page"] == e["page"]
                and abs(n["bbox"][1] - e["bbox"][1]) <= 2 and n["bbox"][0] >= e["bbox"][2]):
            suspects.append((e, n))
    groups: dict[str, list] = {}
    for h, p in suspects:
        groups.setdefault(" ".join(p["text"].split()[:3]), []).append((h, p))
    for grp in groups.values():
        if len(grp) < 2:
            continue
        words = [p["text"].split() for _, p in grp]
        pre = _common_prefix(words)
        rests = [w[len(pre):] for w in words]
        nonempty = [r for r in rests if r]
        if len(nonempty) < 2:
            continue
        suf = _common_prefix([r[::-1] for r in nonempty])[::-1]
        if not suf:
            continue
        for (h, p), r in zip(grp, rests):
            cont = r[:len(r) - len(suf)] if r else []
            if not cont or len(cont) > 8 or r[len(r) - len(suf):] != suf:
                continue
            old_h, old_p = h["text"], p["text"]
            h["text"] = f"{old_h} {' '.join(cont)}"
            p["text"] = " ".join(pre + suf)
            log.append({"fix": "restore_truncated_heading", "page": h["page"], "heading_element": h["element_id"],
                        "paragraph_element": p["element_id"], "heading_before": old_h, "heading_after": h["text"],
                        "paragraph_before": old_p, "paragraph_after": p["text"],
                        "why": "second line of a wrapped table cell was merged into the neighbouring paragraph"})


def _fix_forward_continuations(els: list[dict], log: list[dict], removed: set[str]) -> None:
    """Heading that stops mid-phrase and whose last words open the next paragraph of the same column."""
    for i, h in enumerate(els[:-1]):
        n = els[i + 1]
        if h["type"] != "heading" or n["type"] != "paragraph" or n["page"] != h["page"] \
                or n["element_id"] in removed:
            continue
        gap = n["bbox"][1] - h["bbox"][3]
        if not (-2 <= gap <= 10) or abs(n["bbox"][0] - h["bbox"][0]) > 3:
            continue
        ht, t = h["text"].rstrip(), n["text"].strip()
        if ht.endswith((".", ":", ";", "?")) or CLAUSE_START_RE.match(t):
            continue
        tokens = t.split()
        if t[:1].islower() and len(tokens) <= 12 and not t.endswith("."):
            cont, rest = tokens, []                              # whole short line belongs to the heading
        elif _last_word(ht) in _WRAP_TAIL and t[:1].isupper():
            k = next((j for j, w in enumerate(tokens[:4]) if w.startswith("(")), None)
            cont = tokens[:k] if k else tokens[:1]               # words before "(" or just the first word
            rest = tokens[len(cont):]
        else:
            continue
        if not cont:
            continue
        old_h, old_p = h["text"], n["text"]
        h["text"] = f"{old_h} {' '.join(cont)}"
        if rest:
            n["text"] = " ".join(rest)
        else:
            removed.add(n["element_id"])
            h["bbox"] = [min(h["bbox"][0], n["bbox"][0]), min(h["bbox"][1], n["bbox"][1]),
                         max(h["bbox"][2], n["bbox"][2]), max(h["bbox"][3], n["bbox"][3])]
        log.append({"fix": "restore_truncated_heading" if rest else "merge_split_heading", "page": h["page"],
                    "heading_element": h["element_id"], "paragraph_element": n["element_id"],
                    "heading_before": old_h, "heading_after": h["text"],
                    "paragraph_before": old_p, "paragraph_after": n["text"] if rest else "(removed)",
                    "why": "heading line continued in the next line, which was extracted as a paragraph"})


def _fix_backward_continuations(els: list[dict], log: list[dict], removed: set[str]) -> None:
    """Heading whose first line(s) were extracted as paragraphs directly above it: same line height,
    touching or overlapping vertically, and the paragraph ends on a connecting word (…"and", "in")
    or both are ALL CAPS."""
    for i, h in enumerate(els):
        if h["type"] != "heading":
            continue
        chain, top, j = [], h["bbox"][1], i - 1
        while j >= 0:
            p = els[j]
            if (p["type"] != "paragraph" or p["page"] != h["page"] or p["element_id"] in removed
                    or _BULLET_RE.match(p["text"]) or abs(_height(p) - _height(h)) > 4
                    or not (-14 <= top - p["bbox"][3] <= 5)):
                break
            t = p["text"].strip()
            if not (_last_word(t) in _WRAP_TAIL or (t.isupper() and h["text"].isupper())):
                break
            chain.insert(0, p)
            top, j = p["bbox"][1], j - 1
        if not chain:
            continue
        old = h["text"]
        h["text"] = " ".join([p["text"].strip() for p in chain] + [old])
        for p in chain:
            h["bbox"] = [min(h["bbox"][0], p["bbox"][0]), min(h["bbox"][1], p["bbox"][1]),
                         max(h["bbox"][2], p["bbox"][2]), max(h["bbox"][3], p["bbox"][3])]
            removed.add(p["element_id"])
        log.append({"fix": "merge_split_heading", "page": h["page"], "heading_element": h["element_id"],
                    "removed_paragraph_elements": [p["element_id"] for p in chain], "heading_before": old,
                    "heading_after": h["text"],
                    "why": "first line(s) of the heading were extracted as paragraphs above it"})


def _prev_heading(els: list[dict], idx: int, numbered: bool = False) -> dict | None:
    for e in reversed(els[:idx]):
        if e["type"] == "heading" and (not numbered or re.match(r"^\d{1,3}\.\s", e["text"])):
            return e
    return None


def _promote_clause_titles(els: list[dict], log: list[dict]) -> None:
    """'21. Title…' read as a paragraph (title too long for heading detection) but followed by its first
    sub-clause '21.1' -> it is a clause heading."""
    for i, e in enumerate(els[:-1]):
        m = re.match(r"^(\d{1,3})\.\s+\S", e["text"])
        n = els[i + 1]
        if (e["type"] == "paragraph" and m and not re.match(r"^\d+\.\d", e["text"]) and len(e["text"]) <= 160
                and not e["text"].rstrip().endswith(".") and n["page"] == e["page"]
                and re.match(rf"^{m.group(1)}\.1\.?\s", n["text"])):
            ref = _prev_heading(els, i, numbered=True) or _prev_heading(els, i)
            if not ref:
                continue
            level = ref["level"] if re.match(r"^\d{1,3}\.\s", ref["text"]) else ref["level"] + 1
            e["type"], e["level"] = "heading", level
            log.append({"fix": "promote_paragraph_to_heading", "page": e["page"], "element": e["element_id"],
                        "level": level, "title": e["text"],
                        "why": f"clause {m.group(1)} title followed by its sub-clause {m.group(1)}.1"})


# ------------------------------------------------------------------------- TOC
def _toc_rows(md: str) -> list[tuple[str, int]] | None:
    rows = []
    for line in md.splitlines():
        if re.fullmatch(r"\|[-| ]+\|", line.strip()):
            continue
        m = re.fullmatch(r"\|\s*(.*?)\s*\|\s*(\d+)\s*\|", line.strip())
        if not m:
            return None
        rows.append((m.group(1), int(m.group(2))))
    return rows or None


def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _reconcile_toc(els: list[dict], footers: dict[int, int], log: list[dict]) -> dict | None:
    """TOC page numbers are the document's PRINTED page numbers; outline pages are PDF pages. Rewrite the
    TOC as  Entry | Printed page | PDF page , resolve placeholder numbers ('1') from the document's own
    'See Form … (page number: N)' cross references (or, failing that, from the matching outline heading)."""
    toc_els = [e for e in els if e["type"] == "toc" and _toc_rows(e["text"])]
    if not toc_els:
        return None
    last = els.index(toc_els[-1])
    for e in els[last + 1:]:                       # a continuation page of the TOC that came out as a plain table
        rows = _toc_rows(e["text"]) if e["type"] == "table" else None
        if not rows or len(rows) < 3:
            break
        e["type"] = "toc"
        toc_els.append(e)
    outline = [e for e in els if e["type"] == "heading"]
    offs = [p - n for p, n in footers.items()]
    if offs:
        offset, src = int(statistics.median(offs)), "page footers ('Page N of M')"
    else:
        pairs = []
        for e in toc_els:
            for t, pg in _toc_rows(e["text"]) or []:
                h = next((h for h in outline if _norm_title(h["text"]) == _norm_title(t)), None)
                if h and pg > 1:
                    pairs.append(h["page"] - pg)
        if not pairs:
            return None
        offset, src = int(statistics.median(pairs)), "median of matching outline headings"
    xref = {}
    for e in els:
        if e["type"] == "paragraph":
            m = _SEE_FORM_RE.search(e["text"])
            if m:
                xref[_norm_title(m.group(1))] = int(m.group(2))

    entries, prev, resolved = [], 0, {}
    for e in toc_els:
        new_rows = []
        for title, pg in _toc_rows(e["text"]):
            orig, how = pg, ""
            if pg < prev or (pg == 1 and prev > 1):                   # TOC pages never go backwards -> placeholder
                if _norm_title(title) in xref:
                    pg, how = xref[_norm_title(title)], "page given by the document's own 'See Form … (page number: N)' line"
                else:
                    h = next((h for h in outline if _norm_title(h["text"]) == _norm_title(title)), None)
                    if h:
                        pg, how = h["page"] - offset, "derived from the matching outline heading"
                if pg != orig:
                    resolved[title] = {"printed": pg, "pdf": pg + offset}
            if pg == orig:
                prev = max(prev, pg)                                 # resolved placeholders do not move the cursor
            new_rows.append((title, pg))
            entries.append({"title": title, "printed_page_original": orig, "printed_page": pg,
                            "pdf_page": pg + offset, "note": how})
        e["_rows"] = new_rows
    for e in toc_els:
        e["text"] = "\n".join(["| Entry | Printed page | PDF page |", "|---|---|---|"]
                              + [f"| {t} | {p} | {p + offset} |" for t, p in e.pop("_rows")])
        e["section_path"] = list(toc_els[0]["section_path"])
    log.append({"fix": "reconcile_toc", "elements": [e["element_id"] for e in toc_els], "page_offset": offset,
                "offset_from": src, "rule": "PDF page = printed page + offset",
                "placeholders_resolved": resolved})
    return {"page_offset": offset, "offset_from": src,
            "rule": "pdf_page = printed_page + offset; outline pages are PDF pages", "entries": entries}


def _link_toc_to_outline(toc: dict, outline: list[dict]) -> None:
    for en in toc["entries"]:
        idx = next((i for i, h in enumerate(outline)
                    if _norm_title(h["title"]) == _norm_title(en["title"]) and h["page"] == en["pdf_page"]), None)
        how = "title and page"
        if idx is None:
            idx = next((i for i, h in enumerate(outline) if h["page"] == en["pdf_page"]), None)
            how = "page only (title differs)" if idx is not None else "no outline heading on that page"
        en["outline_index"] = idx
        en["outline_title"] = outline[idx]["title"] if idx is not None else None
        en["matched_by"] = how


def _check_toc_links(toc: dict, outline: list[dict]) -> list[str]:
    """outline_index is the 0-based position in structure.json -> outline. Re-derive and verify every link
    against the FINAL outline (page and title must agree); anything inconsistent is re-linked or cleared."""
    problems = []
    toc["outline_index_base"] = 0
    for en in toc["entries"]:
        i = en.get("outline_index")
        ok = isinstance(i, int) and 0 <= i < len(outline) and outline[i]["page"] == en["pdf_page"] \
            and outline[i]["title"] == en.get("outline_title")
        if not ok:
            problems.append(f"{en['title']}: outline_index {i!r} did not match the outline - re-linked")
            en["outline_index"] = None
        if en["outline_index"] is None:
            _link_toc_to_outline({"entries": [en]}, outline)
        en["outline_page"] = outline[en["outline_index"]]["page"] if en["outline_index"] is not None else None
    return problems


def _promote_toc_targets(els: list[dict], toc: dict, log: list[dict]) -> None:
    """A TOC entry points at a page that has no heading at all: the title is probably the first short
    line at the top of that page, read as a paragraph."""
    for en in toc["entries"]:
        pg = en["pdf_page"]
        if any(e["type"] == "heading" and e["page"] == pg for e in els):
            continue
        idx = next((i for i, e in enumerate(els) if e["page"] == pg and e["type"] == "paragraph"), None)
        if idx is None:
            continue
        e = els[idx]
        if len(e["text"].split()) > 12 or e["bbox"][1] > 150 or e["text"].rstrip().endswith((".", ":")):
            continue
        ref = _prev_heading(els, idx)
        if not ref:
            continue
        e["type"], e["level"] = "heading", ref["level"]
        log.append({"fix": "promote_paragraph_to_heading", "page": pg, "element": e["element_id"],
                    "level": e["level"], "title": e["text"],
                    "why": f"target page of the TOC entry '{en['title']}' had no heading"})


def _numbering_gaps(els: list[dict], footers: dict[int, int]) -> list[dict]:
    """Gaps in the numbered clause headings of long clause-style sections (e.g. 34 -> 43). For each gap the
    text is searched for: present (but not a heading) or absent from the source."""
    gaps, cur, nums = [], None, []

    def close():
        if cur and len(nums) >= 8:
            for (a, ha), (b, hb) in zip(nums, nums[1:]):
                if b - a > 1:
                    missing = list(range(a + 1, b))
                    found = [n for n in missing if any(
                        e["type"] != "heading" and re.match(rf"^{n}(\.\d+)*\.?\s", e["text"])
                        for e in els if e["section_path"][:1] == [cur])]
                    pages = sorted({ha["page"], hb["page"]})
                    pr = [footers.get(p) for p in range(pages[0], pages[-1] + 1)]
                    consec = all(x is not None for x in pr) and pr == list(range(pr[0], pr[0] + len(pr)))
                    gaps.append({
                        "scope": cur, "missing_clauses": f"{missing[0]}-{missing[-1]}" if len(missing) > 1 else str(missing[0]),
                        "after": ha["text"], "before": hb["text"], "pdf_pages": pages,
                        "status": "present in the PDF but not detected as headings" if found else "absent in the source PDF",
                        "evidence": ("No heading, sub-clause (e.g. '%d.1') or text starting with these numbers exists in the "
                                     "extracted document between the two headings" % missing[0])
                                    + ("; printed page numbers are consecutive over these pages, so no page is missing"
                                       if consec else ""),
                        "action": "nothing added: the text does not exist in the document" if not found
                                  else "review: clause text is present"})

    for e in els:
        if e["type"] != "heading":
            continue
        if e["level"] == 1:
            close()
            cur, nums = e["text"], []
        m = re.match(r"^(\d{1,3})\.\s", e["text"])
        if cur and m and e["level"] >= 3 and (not nums or int(m.group(1)) > nums[-1][0]):
            nums.append((int(m.group(1)), e))               # follow the increasing sequence; restarts are sub-lists
    close()
    return gaps


def _postprocess(elements: list[dict], footers: dict[int, int] | None = None) -> tuple[list[dict], dict, list[dict]]:
    """-> (elements, extra structure.json keys, correction log)"""
    footers = footers or {}
    els = [dict(e) for e in elements]
    log: list[dict] = []
    removed: set[str] = set()
    for e in els:                                  # known typos / encoding glitches, also inside tables and the TOC
        fixed = _fix_known_errors(e["text"])
        if fixed != e["text"]:
            log.append({"fix": "known_text_error", "page": e["page"], "element": e["element_id"],
                        "before": e["text"][:200], "after": fixed[:200]})
            e["text"] = fixed
    _fix_wrapped_cells(els, log)
    _fix_forward_continuations(els, log, removed)
    _fix_backward_continuations(els, log, removed)
    els = [e for e in els if e["element_id"] not in removed]
    _promote_clause_titles(els, log)
    toc = _reconcile_toc(els, footers, log)
    if toc:
        _promote_toc_targets(els, toc, log)
    _assign_section_paths(els)
    extra: dict = {}
    if toc:
        _link_toc_to_outline(toc, [{"title": e["text"], "page": e["page"]} for e in els if e["type"] == "heading"])
        extra["toc_reconciled"] = toc
    extra["numbering_gaps"] = _numbering_gaps(els, footers)
    return els, extra, log


# ------------------------------------------------------------------- stage
def ingest(project) -> list[str]:
    """Stage function used with Project.run_stage('ingest', ingest)."""
    pdf = project.rfp_path
    if pdf.suffix.lower() != ".pdf":
        raise NotImplementedError("DOCX ingestion not implemented yet (PDF only)")

    warnings: list[str] = []
    pages = []
    doc = pymupdf.open(pdf)
    try:
        for page in doc:
            pages.append(_scan_page(page))
            if not pages[-1]["lines"] and not pages[-1]["tables"]:
                warnings.append(f"page {page.number + 1}: no extractable text (scanned image?)")
        pdf_toc = doc.get_toc()
    finally:
        doc.close()                                # release the file (Windows keeps it locked otherwise)

    footers: dict[int, int] = {}              # PDF page -> printed page number ("Page 1 of 101" on PDF page 4)
    for p_no, p in enumerate(pages, start=1):
        for ln in p["lines"]:
            m = _FOOTER_RE.search(ln["text"])
            if m and ln["bbox"][1] > p["height"] * (1 - 2 * MARGIN_FRAC):
                footers[p_no] = int(m.group(1))
                break
    removed = _strip_margins(pages)
    _set_vocab(pages)                        # needed by glue repair / de-hyphenation
    styles: dict = {}                        # font styles, to tune heading detection
    for p in pages:
        for ln in p["lines"]:
            s = styles.setdefault((ln["size"], ln["bold"]), {"lines": 0, "sample": ln["text"][:60]})
            s["lines"] += 1
    font_styles = [{"size": k[0], "bold": k[1], **v}
                   for k, v in sorted(styles.items(), key=lambda kv: -kv[1]["lines"])[:12]]
    elements = _build_elements(pages)
    extra: dict = {}
    corrections: list[dict] = []
    try:
        elements, extra, corrections = _postprocess(elements, footers)
    except Exception as exc:                  # never lose the ingest because a repair failed
        warnings.append(f"structure repairs skipped: {type(exc).__name__}: {exc}")
    headings = [e for e in elements if e["type"] == "heading"]
    tables = [e for e in elements if e["type"] == "table"]
    if len(headings) < 3:
        warnings.append("fewer than 3 headings detected - chunking will fall back to page windows")

    out = project.path("parsed")
    with (out / "elements.jsonl").open("w", encoding="utf-8") as f:
        for e in elements:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    with (out / "tables.jsonl").open("w", encoding="utf-8") as f:
        for p_no, p in enumerate(pages, start=1):
            for i, t in enumerate(p["tables"]):
                f.write(json.dumps({"table_id": f"t{p_no:04d}-{i}", "page": p_no,
                                    "rows": [[_fix_known_errors(c) if isinstance(c, str) else c for c in r]
                                             for r in t["rows"]],
                                    "markdown": _fix_known_errors(t["markdown"])},
                                   ensure_ascii=False) + "\n")
    outline = [{"level": h["level"], "title": h["text"], "page": h["page"]} for h in headings]
    if "toc_reconciled" in extra:
        out_list = [{"title": h["title"], "page": h["page"]} for h in outline]
        _link_toc_to_outline(extra["toc_reconciled"], out_list)           # indices into THIS outline, 0-based
        for msg in _check_toc_links(extra["toc_reconciled"], out_list):
            warnings.append("toc_reconciled: " + msg)
    (out / "structure.json").write_text(json.dumps({
        "toc_from_pdf": pdf_toc, "outline": outline, **extra,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / "corrections_report.json").write_text(json.dumps(
        {"corrections": corrections, "numbering_gaps": extra.get("numbering_gaps", [])},
        indent=2, ensure_ascii=False), encoding="utf-8")
    (out / "ingest_report.json").write_text(json.dumps({
        "pages": len(pages), "elements": len(elements), "headings": len(headings),
        "tables": len(tables), "header_footer_lines_removed": removed,
        "characters": sum(len(e["text"]) for e in elements), "auto_corrections": len(corrections),
        "warnings": warnings,
        "font_styles": font_styles,
    }, indent=2), encoding="utf-8")

    print(f"Ingested {len(pages)} pages: {len(headings)} headings, {len(tables)} tables, "
          f"{len(elements)} elements. Warnings: {len(warnings)}")
    return ["parsed/elements.jsonl", "parsed/tables.jsonl",
            "parsed/structure.json", "parsed/ingest_report.json", "parsed/corrections_report.json"]