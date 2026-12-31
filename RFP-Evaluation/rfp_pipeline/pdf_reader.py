"""Stages 1-3: open the PDF, classify each page, and extract positioned lines of text.

PyMuPDF reports justified text in some generated PDFs (EPADS) as one "line" per word. Here, pieces that sit on the
same baseline and close together are joined back into one line, while pieces far apart on the same row (table
columns, such as a criterion and its "Yes" or its marks) stay separate, so column position can be used later.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pymupdf

from .models import Line, Page
from .normalize import clean_text

SAME_ROW = 2.5      # points: pieces whose tops differ by less than this are on the same row
# Measured on the CDNS RFP: gaps between words of justified text stay below ~1.6x the font size, gaps between table
# columns (marks, "Yes", cells) are wider. List markers ("1)", "b.", "iii)", bullets) sit further from their text
# but belong to it.
WORD_GAP = 1.6      # x font size
MARKER_GAP = 30.0   # points
LIST_MARKER = re.compile(r"^(\d{1,2}[.)]|[a-z]{1,2}[.)]|[ivxlc]{1,5}\)|[•●▪■◦�\-–])$", re.I)
LOW_CONF = 0.85     # OCR lines below this confidence are counted, and numbers from them are flagged for checking
SCANNED_MAX_CHARS = 30
MIXED_IMAGE_SHARE = 0.30


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _pieces(page: pymupdf.Page, number: int) -> list[Line]:
    pieces = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            text = clean_text("".join(s["text"] for s in line["spans"]))
            x0, y0, x1, y1 = line["bbox"]
            pieces.append(Line(page=number, x0=x0, y0=y0, x1=x1, y1=y1, text=text,
                               size=round(spans[0]["size"], 1), bold=bool(spans[0]["flags"] & 16)))
    return pieces


def _same_row(a: Line, b: Line, ocr: bool) -> bool:
    if not ocr:
        return abs(a.y0 - b.y0) <= SAME_ROW
    # OCR boxes on one row differ in height; compare their vertical centres instead
    tolerance = max(SAME_ROW, 0.4 * min(a.y1 - a.y0, b.y1 - b.y0))
    return abs((a.y0 + a.y1) / 2 - (b.y0 + b.y1) / 2) <= tolerance


def _rows_to_lines(pieces: list[Line], ocr: bool = False) -> list[Line]:
    """Groups pieces into rows by height, then joins pieces within a row that are close together."""
    pieces.sort(key=lambda p: (p.y0, p.x0))
    rows: list[list[Line]] = []
    for p in pieces:
        if rows and _same_row(rows[-1][0], p, ocr):
            rows[-1].append(p)
        else:
            rows.append([p])
    lines = []
    for row in rows:
        row.sort(key=lambda p: p.x0)
        current = row[0]
        for p in row[1:]:
            gap = p.x0 - current.x1
            if gap <= WORD_GAP * current.size or (gap <= MARKER_GAP and LIST_MARKER.match(current.text)):
                conf = min(c for c in (current.conf, p.conf) if c is not None) if (current.conf or p.conf) else None
                current = Line(page=current.page, x0=current.x0, y0=min(current.y0, p.y0), x1=p.x1,
                               y1=max(current.y1, p.y1), text=f"{current.text} {p.text}",
                               size=max(current.size, p.size), bold=current.bold, source=current.source, conf=conf)
            else:
                lines.append(current)
                current = p
        lines.append(current)
    return lines


def _kind(page: pymupdf.Page, chars: int, watermarks: set[int]) -> str:
    """digital: text layer only; scanned: no usable text; mixed: text plus large images that may hold more text.
    Images repeated on most pages (logos, EPADS watermark) are ignored."""
    if chars < SCANNED_MAX_CHARS:
        return "scanned"
    area = page.rect.width * page.rect.height
    covered = 0.0
    for info in page.get_image_info(xrefs=True):
        if info.get("xref") in watermarks:
            continue
        r = pymupdf.Rect(info["bbox"]) & page.rect
        covered += r.width * r.height
    return "mixed" if area and covered / area >= MIXED_IMAGE_SHARE else "digital"


def _watermarks(doc: pymupdf.Document) -> set[int]:
    """Images that appear on at least 40% of pages (and 3+ pages)."""
    counts: dict[int, int] = {}
    for page in doc:
        for xref in {img[0] for img in page.get_images()}:
            counts[xref] = counts.get(xref, 0) + 1
    needed = max(3, int(doc.page_count * 0.4))
    return {xref for xref, n in counts.items() if n >= needed}


def read_pdf(path: str | Path, ocr: bool = True, progress=None) -> tuple[dict, list[Page]]:
    """Returns document metadata and every page with its positioned lines (headers/footers still included).
    With ocr=True, scanned pages are read by OCR and large images on mixed pages are read too (cached)."""
    path = Path(path)
    doc = pymupdf.open(path)
    if doc.needs_pass:
        raise ValueError(f"{path.name} is password-protected")
    sha256 = file_hash(path)
    watermarks = _watermarks(doc)
    pages = []
    for i, page in enumerate(doc):
        lines = _rows_to_lines(_pieces(page, i + 1))
        chars = sum(len(l.text) for l in lines)
        pages.append(Page(number=i + 1, width=page.rect.width, height=page.rect.height,
                          kind=_kind(page, chars, watermarks), lines=lines))

    to_read = [p for p in pages if p.kind in ("scanned", "mixed")] if ocr else []
    if to_read:
        from . import ocr as ocr_mod
        tracker = ocr_mod.Progress(len(to_read), progress or ocr_mod.print_progress)
        for p in to_read:
            cached = p.kind == "scanned" and ocr_mod.is_cached(sha256, p.number)
            if p.kind == "scanned":
                found = ocr_mod.ocr_page(doc[p.number - 1], p.number, sha256)
            else:
                found = ocr_mod.ocr_images(doc[p.number - 1], p.number, sha256, p.lines, watermarks)
            p.lines = p.lines + _rows_to_lines(found, ocr=True)
            tracker.step(p.number, cached)

    ocr_lines = [l for p in pages for l in p.lines if l.source == "ocr"]
    meta = {
        "file": path.name,
        "sha256": sha256,
        "page_count": doc.page_count,
        "has_bookmarks": bool(doc.get_toc()),
        "watermark_images_ignored": len(watermarks),
        "page_kinds": {k: sum(1 for p in pages if p.kind == k) for k in ("digital", "mixed", "scanned")},
        "ocr": {
            "enabled": ocr,
            "pages_read": len(to_read),
            "lines": len(ocr_lines),
            "mean_confidence": round(sum(l.conf for l in ocr_lines) / len(ocr_lines), 3) if ocr_lines else None,
            "low_confidence_lines": sum(1 for l in ocr_lines if l.conf < LOW_CONF),
        },
    }
    doc.close()
    return meta, pages
