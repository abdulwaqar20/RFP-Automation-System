"""Data shapes shared by every stage. Everything keeps its source: PDF page, printed page and section."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Optional


@dataclass
class Line:
    """One visual line of text (or one cell when a row has separate columns)."""
    page: int                 # PDF page, 1-based
    x0: float
    y0: float
    x1: float
    y1: float
    text: str                 # verbatim, whitespace-normalized
    size: float               # font size of the first span (for OCR: estimated from the text height)
    bold: bool
    section: Optional[str] = None
    source: str = "text"      # text (PDF text layer) | ocr
    conf: Optional[float] = None   # OCR confidence 0-1


@dataclass
class Page:
    number: int                       # PDF page, 1-based
    width: float
    height: float
    kind: str                         # digital | scanned | mixed
    printed: Optional[int] = None     # page number printed in the footer, when there is one
    lines: list[Line] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)   # header/footer text taken out (kept for audit)


@dataclass
class Section:
    title: str
    level: int
    page: int                 # PDF page where it starts
    y: float                  # vertical position of its heading on that page
    printed: Optional[int]
    end_page: int = 0
    boilerplate: bool = False
    found_by: str = "toc"     # toc | heading


@dataclass
class Paragraph:
    text: str
    page: int
    printed: Optional[int]
    section: Optional[str]
    boilerplate: bool
    pages: list[int] = field(default_factory=list)
    ocr_conf: Optional[float] = None    # lowest OCR confidence among its lines (None = text layer)


@dataclass
class SourceRef:
    pdf_page: int
    printed_page: Optional[int]
    section: Optional[str]
    text: str                 # verbatim quote (for OCR: the OCR reading, spaces restored)
    ocr_conf: Optional[float] = None


@dataclass
class Finding:
    id: str
    category: str             # see plan.md §6
    kind: str                 # mandatory | scored | informational
    summary: str
    data: dict
    sources: list[SourceRef]
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)
