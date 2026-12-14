"""Stage 4: remove repeated headers/footers, and read the printed page number before throwing the footer away.

A line counts as header/footer when it sits in the top or bottom band of the page and the same text (with digits
masked, so "Page 4 of 101" and "Page 5 of 101" match) appears on many pages.
"""
from __future__ import annotations

import re
from collections import Counter

from .models import Page

BAND = 0.07            # top/bottom share of the page height where headers and footers live
MIN_SHARE = 0.4        # a text must repeat on at least this share of pages to count as header/footer
CONSISTENT_SHARE = 0.8  # printed page numbers are trusted only if this share of them follow one offset
PRINTED_PAGE = [
    re.compile(r"\bpage\s+(\d{1,4})\s*(?:of|/)\s*\d{1,4}\b", re.I),
    re.compile(r"^(?:page\s+)?(\d{1,4})$", re.I),
    re.compile(r"^-\s*(\d{1,4})\s*-$"),
]


def _signature(text: str) -> str:
    return re.sub(r"\d+", "#", text.lower()).strip()


def _in_band(line, page: Page) -> bool:
    return line.y1 <= page.height * BAND or line.y0 >= page.height * (1 - BAND)


def strip_headers_footers(pages: list[Page]) -> dict:
    """Removes header/footer lines in place and sets page.printed. Returns a summary for the processing report."""
    text_pages = [p for p in pages if p.lines]
    counts = Counter()
    for page in text_pages:
        counts.update({_signature(l.text) for l in page.lines if _in_band(l, page)})
    needed = max(3, int(len(text_pages) * MIN_SHARE))
    repeating = {sig for sig, n in counts.items() if n >= needed}

    for page in text_pages:
        keep = []
        for line in page.lines:
            if _in_band(line, page) and _signature(line.text) in repeating:
                page.removed.append(line.text)
                if page.printed is None:
                    for pattern in PRINTED_PAGE:
                        m = pattern.search(line.text)
                        if m:
                            page.printed = int(m.group(1))
                            break
            else:
                keep.append(line)
        page.lines = keep

    offsets = Counter(p.number - p.printed for p in pages if p.printed is not None)
    numbered = sum(offsets.values())
    offset, share = (offsets.most_common(1)[0][0], offsets.most_common(1)[0][1] / numbered) if numbered else (None, 0)
    consistent = numbered >= max(3, len(pages) * 0.5) and share >= CONSISTENT_SHARE
    if numbered and not consistent:
        # numbering restarts per part, or OCR misread it: citing it would confuse; PDF page numbers are used instead
        for p in pages:
            p.printed = None
    return {
        "header_footer_patterns": sorted(repeating),
        "pages_with_printed_number": numbered if consistent else 0,
        "printed_page_offset": offset if consistent else None,
        "printed_numbering": "consistent" if consistent else ("inconsistent: PDF page numbers are used" if numbered
                                                              else "none: PDF page numbers are used"),
    }
