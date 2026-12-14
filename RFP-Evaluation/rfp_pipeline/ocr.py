"""Stage 3 (scanned and mixed pages): OCR with RapidOCR, turned into the same positioned lines as text-layer pages.

- Scanned pages are rendered and read whole; on mixed pages only the large images are read, and OCR text that
  overlaps the existing text layer is dropped.
- OCR is slow on a CPU (measured ~8.5 s per text-heavy page on 8 cores; running pages in parallel does not help
  because the engine already uses every core), so results are cached per file hash + page + settings: a
  document is read once, later runs take seconds. Cache folder: $RFP_CACHE_DIR or <project>/.cache
- OCR drops spaces ("Governmentof Sindh"); `repair_spaces` restores them. The raw OCR text stays in the cache.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pymupdf

from .models import Line
from .normalize import repair_spaces

DPI = 150                 # measured on SPHF p.1: 200 dpi found 50 vs 48 boxes, slightly slower; 150 is enough
RETRY_DPI = 200           # second reading of pages where a line seems to be missing
MIN_IMAGE_SHARE = 0.05   # images smaller than this share of the page are not read on mixed pages
ENGINE = "rapidocr-onnxruntime"
_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as exc:
            raise RuntimeError("OCR needs rapidocr_onnxruntime: pip install -r requirements.txt") from exc
        _engine = RapidOCR()
    return _engine


# the project folder, not the current folder: the cache must be found wherever the app is started from
DEFAULT_CACHE = Path(__file__).resolve().parents[1] / ".cache"


def cache_dir() -> Path:
    return Path(os.environ.get("RFP_CACHE_DIR") or DEFAULT_CACHE)


def _cache_file(sha256: str, page: int, clip: pymupdf.Rect | None, dpi: int = DPI) -> Path:
    root = cache_dir() / "ocr" / sha256[:16]
    where = "page" if clip is None else "clip-" + "-".join(str(round(v)) for v in clip)
    return root / f"{page:04d}-{where}-{dpi}dpi.json"


def _raw_ocr(page: pymupdf.Page, clip: pymupdf.Rect | None, dpi: int = DPI) -> list[dict]:
    import numpy as np

    pix = page.get_pixmap(dpi=dpi, clip=clip, colorspace=pymupdf.csRGB)
    image = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    result, _ = _get_engine()(image)
    scale = 72 / dpi
    ox, oy = (clip.x0, clip.y0) if clip is not None else (0.0, 0.0)
    boxes = []
    for points, text, score in result or []:
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        boxes.append({"x0": ox + min(xs) * scale, "y0": oy + min(ys) * scale, "x1": ox + max(xs) * scale,
                      "y1": oy + max(ys) * scale, "text": text, "conf": round(float(score), 3)})
    return boxes


def ocr_boxes(page: pymupdf.Page, number: int, sha256: str, clip: pymupdf.Rect | None = None,
              dpi: int = DPI) -> list[dict]:
    cache = _cache_file(sha256, number, clip, dpi)
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))["boxes"]
    boxes = _raw_ocr(page, clip, dpi)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"engine": ENGINE, "dpi": dpi, "boxes": boxes}), encoding="utf-8")
    return boxes


def missing_line_suspected(boxes: list[dict]) -> bool:
    """A line the detector skipped leaves a trace: an unusually large gap above a line that starts in lowercase,
    i.e. mid-sentence ("authorities." ... gap ... "providing these types of services")."""
    rows = sorted(boxes, key=lambda b: b["y0"])
    pitches = sorted(b["y0"] - a["y0"] for a, b in zip(rows, rows[1:]) if 2 < b["y0"] - a["y0"] < 60)
    if len(pitches) < 5:
        return False
    pitch = pitches[len(pitches) // 2]
    for a, b in zip(rows, rows[1:]):
        overlap = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"]) > 0
        if overlap and b["y0"] - a["y0"] > 2.2 * pitch and b["text"][:1].islower():
            return True
    return False


def _union(first: list[dict], second: list[dict]) -> list[dict]:
    """Adds boxes from a second reading whose centre is not already covered by the first reading."""
    added = []
    for b in second:
        cx, cy = (b["x0"] + b["x1"]) / 2, (b["y0"] + b["y1"]) / 2
        if not any(a["x0"] - 2 <= cx <= a["x1"] + 2 and a["y0"] - 2 <= cy <= a["y1"] + 2 for a in first):
            added.append(b)
    return first + added


def boxes_to_lines(boxes: list[dict], number: int) -> list[Line]:
    lines = []
    for b in boxes:
        text = repair_spaces(b["text"])
        if not text:
            continue
        # OCR gives no font size: the box height in points is a stable stand-in (only relative sizes are used)
        lines.append(Line(page=number, x0=b["x0"], y0=b["y0"], x1=b["x1"], y1=b["y1"], text=text,
                          size=round(b["y1"] - b["y0"], 1), bold=False, source="ocr", conf=b["conf"]))
    return lines


def ocr_page(page: pymupdf.Page, number: int, sha256: str) -> list[Line]:
    """Reads a whole page; pages where a skipped line is suspected are read again at RETRY_DPI and the missing
    lines added (measured: a line missed at 150 dpi on a Sindh bidding document was found at 200 dpi)."""
    boxes = ocr_boxes(page, number, sha256)
    if missing_line_suspected(boxes):
        boxes = _union(boxes, ocr_boxes(page, number, sha256, dpi=RETRY_DPI))
    return boxes_to_lines(boxes, number)


def ocr_images(page: pymupdf.Page, number: int, sha256: str, existing: list[Line],
               skip_xrefs: set[int]) -> list[Line]:
    """Reads the large images of a mixed page; keeps only text not already in the text layer."""
    area = page.rect.width * page.rect.height
    found: list[Line] = []
    for info in page.get_image_info(xrefs=True):
        if info.get("xref") in skip_xrefs:
            continue
        clip = pymupdf.Rect(info["bbox"]) & page.rect
        if clip.is_empty or clip.width * clip.height < area * MIN_IMAGE_SHARE:
            continue
        for line in boxes_to_lines(ocr_boxes(page, number, sha256, clip), number):
            cx, cy = (line.x0 + line.x1) / 2, (line.y0 + line.y1) / 2
            if not any(e.x0 <= cx <= e.x1 and e.y0 <= cy <= e.y1 for e in existing):
                found.append(line)
    return found


def print_progress(stage: str, done: int, total: int, note: str = "") -> None:
    """Default progress reporter (command line): one line per step on stderr."""
    print(f"  {stage} {done}/{total} {note}".rstrip(), file=sys.stderr, flush=True)


class Progress:
    """Reports OCR progress per page through a callback (stage, done, total, note)."""

    def __init__(self, total: int, report=print_progress):
        self.total, self.done, self.start, self.report = total, 0, time.perf_counter(), report
        self.fresh = 0   # pages actually OCR'd (not from cache), for the time estimate

    def step(self, number: int, cached: bool) -> None:
        self.done += 1
        note = "(cached)" if cached else ""
        if not cached:
            self.fresh += 1
            per_page = (time.perf_counter() - self.start) / self.fresh
            note = f"~{per_page * (self.total - self.done) / 60:.0f} min left"
        self.report("OCR page", self.done, self.total, note)


def is_cached(sha256: str, number: int) -> bool:
    return _cache_file(sha256, number, None).is_file()
