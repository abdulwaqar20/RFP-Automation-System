"""Phase 3 - chunking.

Reads parsed/elements.jsonl (Phase 2) and writes chunks/chunks.jsonl.

Rules
  * Chunks never cross a section boundary (traceability: one chunk -> one section).
  * Table-of-contents elements are skipped.
  * A table is its own chunk; big tables are split by rows with the header repeated.
  * An intro line ending in ':' stays with the list that follows it.
  * An oversized paragraph is split at sentence boundaries with a small overlap.
  * Every chunk carries: chunk_id, doc_id, page_start/page_end, section_path,
    heading, part, element_ids, chunk_type, est_tokens.
  * `text` is what the LLM reads; `embed_text` = section path + text and is what
    BGE-M3 and BM25 index (so "Annex 2 > 2.1 HR" context is searchable).
"""
from __future__ import annotations

import json
import re
import statistics
from collections import Counter

from rfp_sys.config import SETTINGS, ChunkConfig

BULLET_RE = re.compile(r"^[•▪●◦○]\s*")
SENT_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+(?=[A-Z0-9(•●])")
LIST_ITEM_RE = re.compile(r"^(?:- |\d{1,2}[.)]\s|\([a-z]{1,3}\)\s|[a-z][.)]\s)")


def est_tokens(text: str) -> int:
    """Cheap token estimate (English): ~1.3 tokens per word."""
    return int(len(text.split()) * 1.3) + 1


# ---------------------------------------------------------------- splitting
def split_long_text(text: str, max_t: int, overlap_t: int) -> list[str]:
    pieces: list[str] = []
    cur: list[str] = []
    cur_t = 0
    for sent in SENT_SPLIT_RE.split(text):
        if est_tokens(sent) > max_t:                     # no punctuation: split by words
            words, step = sent.split(), max(int(max_t / 1.3), 1)
            subs = [" ".join(words[i:i + step]) for i in range(0, len(words), step)]
        else:
            subs = [sent]
        for s in subs:
            t = est_tokens(s)
            if cur and cur_t + t > max_t:
                pieces.append(" ".join(cur))
                carry, ct = [], 0                        # overlap: last sentences
                for x in reversed(cur):
                    xt = est_tokens(x)
                    if ct + xt > overlap_t:
                        break
                    carry.insert(0, x)
                    ct += xt
                cur, cur_t = carry, ct
            cur.append(s)
            cur_t += t
    if cur:
        pieces.append(" ".join(cur))
    return pieces


def split_table(markdown: str, max_t: int) -> list[str]:
    lines = markdown.split("\n")
    if est_tokens(markdown) <= max_t or len(lines) < 4:
        return [markdown]
    header, rows = lines[:2], lines[2:]
    pieces, cur, cur_t = [], [], est_tokens("\n".join(header))
    for r in rows:
        rt = est_tokens(r)
        if cur and cur_t + rt > max_t:
            pieces.append("\n".join(header + cur))
            cur, cur_t = [], est_tokens("\n".join(header))
        cur.append(r)
        cur_t += rt
    if cur:
        pieces.append("\n".join(header + cur))
    return pieces


# ----------------------------------------------------------------- chunking
def build_chunks(elements: list[dict], doc_id: str, cfg: ChunkConfig) -> list[dict]:
    # 1) group consecutive body elements that share a section path
    groups: list[dict] = []
    for e in elements:
        if e["type"] in ("heading", "toc"):
            continue
        path = tuple(e["section_path"])
        if groups and groups[-1]["path"] == path:
            groups[-1]["els"].append(e)
        else:
            groups.append({"path": path, "els": [e]})

    chunks: list[dict] = []

    def add(path, units, kind, text=None):
        text = text if text is not None else "\n".join(u["text"] for u in units)
        n = len(chunks) + 1
        chunks.append({
            "chunk_id": f"c{n:05d}",
            "doc_id": doc_id,
            "page_start": min(u["page"] for u in units),
            "page_end": max(u["page"] for u in units),
            "part": path[0] if path else "",
            "heading": path[-1] if path else "",
            "section_path": list(path),
            "element_ids": [u["element_id"] for u in units],
            "chunk_type": kind,
            "est_tokens": est_tokens(text),
            "text": text,
            "embed_text": (" > ".join(path) + "\n" + text) if path else text,
        })

    for g in groups:
        path, buf, buf_t = g["path"], [], 0

        def flush():
            nonlocal buf, buf_t
            if buf:
                items = sum(1 for u in buf if LIST_ITEM_RE.match(u["text"]))
                add(path, buf, "list" if items * 2 >= len(buf) and len(buf) > 1 else "text")
            buf, buf_t = [], 0

        for e in g["els"]:
            if e["type"] == "table":
                flush()
                for piece in split_table(e["text"], cfg.max_tokens):
                    add(path, [e], "table", text=piece)
                continue
            unit = {"text": BULLET_RE.sub("- ", e["text"]), "page": e["page"],
                    "element_id": e["element_id"]}
            unit["t"] = est_tokens(unit["text"])
            if unit["t"] > cfg.max_tokens:                       # oversized paragraph
                flush()
                for piece in split_long_text(unit["text"], cfg.max_tokens, cfg.overlap_tokens):
                    add(path, [unit], "text", text=piece)
                continue
            if buf and buf_t + unit["t"] > cfg.max_tokens:
                carry = [buf.pop()] if buf[-1]["text"].rstrip().endswith(":") and len(buf) > 1 else []
                flush()
                buf, buf_t = carry, sum(u["t"] for u in carry)
            buf.append(unit)
            buf_t += unit["t"]
            if buf_t >= cfg.target_tokens and not unit["text"].rstrip().endswith(":"):
                flush()
        flush()
    return _renumber(_merge_small(chunks, cfg))


def _common_prefix(a: list[str], b: list[str]) -> list[str]:
    out = []
    for x, y in zip(a, b):
        if x != y:
            break
        out.append(x)
    return out


def _merge_small(chunks: list[dict], cfg: ChunkConfig) -> list[dict]:
    """Join neighbouring short chunks of the same parent section (e.g. clauses
    '1. Scope', '2. Source of Funds' with one-line bodies) up to target size.
    Sub-headings are written into the text so nothing is lost."""
    out: list[dict] = []
    for c in chunks:
        c["sections"] = [c["heading"]] if c["heading"] else []
        prev = out[-1] if out else None
        if prev and "table" not in (prev["chunk_type"], c["chunk_type"]) \
                and prev["est_tokens"] + c["est_tokens"] <= cfg.target_tokens:
            common = _common_prefix(prev["section_path"], c["section_path"])
            longest = max(len(prev["section_path"]), len(c["section_path"]))
            if common and len(common) >= longest - 1:
                def with_heading(ch):
                    h = ch["heading"]
                    return f"{h}\n{ch['text']}" if h and len(ch["section_path"]) > len(common) else ch["text"]
                if not prev.get("merged"):
                    prev["text"] = with_heading(prev)
                text = prev["text"] + "\n" + with_heading(c)
                prev.update(
                    text=text,
                    section_path=common,
                    heading=common[-1],
                    sections=prev["sections"] + c["sections"],
                    element_ids=prev["element_ids"] + c["element_ids"],
                    page_end=max(prev["page_end"], c["page_end"]),
                    page_start=min(prev["page_start"], c["page_start"]),
                    chunk_type="text",
                    est_tokens=est_tokens(text),
                    embed_text=" > ".join(common) + "\n" + text,
                    merged=True,
                )
                continue
        out.append(c)
    for c in out:
        c.pop("merged", None)
    return out


def _renumber(chunks: list[dict]) -> list[dict]:
    for i, c in enumerate(chunks, start=1):
        c["chunk_id"] = f"c{i:05d}"
    return chunks


def report(chunks: list[dict], cfg: ChunkConfig) -> dict:
    toks = [c["est_tokens"] for c in chunks] or [0]
    return {
        "chunks": len(chunks),
        "by_type": dict(Counter(c["chunk_type"] for c in chunks)),
        "by_part": dict(Counter(c["part"] or "(no section)" for c in chunks)),
        "tokens": {"min": min(toks), "median": int(statistics.median(toks)), "max": max(toks)},
        "tiny_chunks_lt_40_tokens": sum(1 for t in toks if t < 40),
        "over_max": [c["chunk_id"] for c in chunks if c["est_tokens"] > cfg.max_tokens * 1.2],
    }


# -------------------------------------------------------------------- stage
def chunk(project) -> list[str]:
    src = project.path("parsed", "elements.jsonl")
    elements = [json.loads(l) for l in src.read_text(encoding="utf-8").splitlines() if l.strip()]
    chunks = build_chunks(elements, project.job_id, SETTINGS.chunking)

    out = project.path("chunks")
    with (out / "chunks.jsonl").open("w", encoding="utf-8") as f:
        for c in chunks:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    rep = report(chunks, SETTINGS.chunking)
    (out / "chunk_report.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False),
                                           encoding="utf-8")
    print(f"Created {rep['chunks']} chunks (median {rep['tokens']['median']} tokens, "
          f"max {rep['tokens']['max']}, tiny {rep['tiny_chunks_lt_40_tokens']})")
    return ["chunks/chunks.jsonl", "chunks/chunk_report.json"]