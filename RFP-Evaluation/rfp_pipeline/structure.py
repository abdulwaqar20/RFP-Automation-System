"""Stage 5: find the sections of the document and rebuild paragraphs.

Sections come from the printed table of contents when there is one (most tenders have no PDF bookmarks): each entry
is located by its printed page number and confirmed by finding its heading (a line in a larger font) on that page.
Without a table of contents, large-font lines are used as headings.
"""
from __future__ import annotations

import re
from collections import Counter

from .models import Line, Page, Paragraph, Section

TOC_TITLE = re.compile(r"^(table of )?contents$", re.I)
# Standard section names of Pakistani / World Bank style bidding documents (plan.md Appendix A). Used to find
# headings when there is no table of contents — font size is unreliable on scanned pages.
KNOWN_HEADING = re.compile(
    r"^(?:part\s*\w+\s*[-–:.]?\s*)?(?:section\s*[ivxl\d]+\s*[-–:.]?\s*)?"
    r"(instructions to bidders|instructions to consultants|bid data sheet|bidding data sheet|data sheet|"
    r"general conditions of contract|special conditions of contract|schedule of requirements|"
    r"technical specifications?|terms of reference|scope of (?:work|services)|evaluation criteria|"
    r"qualification criteria|eligibility criteria|bidding forms|sample forms|contract forms?|price schedule|"
    r"invitation for bids|eligible countries|"
    r"(?:annex(?:ure)?|appendix|schedule)\s*[-–]?\s*(?:[ivx]{1,4}|\d{1,2}|[a-z])\b(?:[\s:–-]+[A-Z][^.]{0,70})?)\.?$",
    re.I)
SECTION_PREFIX = re.compile(r"^(?:part|section)\b", re.I)
# Standard text that is the same in every tender of a template. Still read, but its facts rank below the
# tender-specific data sheet, and its generic "may be rejected" clauses are kept out of the summary.
BOILERPLATE = ("instructions to bidders", "instructions to consultants", "general conditions of contract",
               "contract form", "integrity pact", "performance guarantee form", "bid securing declaration",
               "bid security form", "bank guarantee")
GLUED_NUMBER = re.compile(r"^(.*?[A-Za-z)\]:])\s*(\d{1,4})$")
NUMBERED_START = re.compile(r"^(\d+(\.\d+)*\.?\s|[•●▪■◦\-–]\s|[A-Z]\.\s|\(\w{1,3}\)\s|BDS Clause Number|Number of GC Clause)")
SENTENCE_END = re.compile(r"[.:;!?]$")


def body_font_size(pages: list[Page]) -> float:
    sizes = Counter(l.size for p in pages for l in p.lines for _ in range(max(1, len(l.text) // 20)))
    return sizes.most_common(1)[0][0] if sizes else 11.0


def _norm(text: str) -> str:
    text = re.sub(r"^\d+\.\s*", "", text.lower())
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def parse_toc(pages: list[Page]) -> list[dict]:
    """Entries of the printed table of contents: [{"title", "level", "printed"}]."""
    start = next((p for p in pages[:8] for l in p.lines if TOC_TITLE.match(l.text.strip())), None)
    if start is None:
        return []
    entries: list[dict] = []
    for page in pages[start.number - 1:start.number + 4]:
        found = []
        lines = sorted(page.lines, key=lambda l: (l.y0, l.x0))
        numbers = [l for l in lines if re.fullmatch(r"\d{1,4}", l.text) and l.x0 > page.width * 0.6]
        for line in lines:
            if line in numbers or TOC_TITLE.match(line.text.strip()):
                continue
            number = next((n for n in numbers if abs(n.y0 - line.y0) <= 3), None)
            if number is not None:
                found.append({"title": line.text, "printed": int(number.text), "x": line.x0})
                continue
            m = GLUED_NUMBER.match(line.text)  # "...Installed Systems72"
            if m:
                found.append({"title": m.group(1).strip(), "printed": int(m.group(2)), "x": line.x0})
        if not found:
            break
        entries.extend(found)
    # indentation -> level
    xs = sorted({round(e["x"]) for e in entries})
    levels: dict[int, int] = {}
    for x in xs:
        levels[x] = next((lvl for known, lvl in levels.items() if abs(known - x) <= 3), len(set(levels.values())) + 1)
    for e in entries:
        e["level"] = levels[round(e["x"])]
        del e["x"]
    # page numbers that go backwards are broken (e.g. a run of "1"s): the entry is found by its heading instead
    last = 0
    for e in entries:
        if e["printed"] < last:
            e["printed"] = None
        else:
            last = e["printed"]
    return entries


def _find_heading(title: str, pages: list[Page], candidates: list[int], min_size: float) -> Line | None:
    target = _norm(title)
    if not target:
        return None
    for number in candidates:
        if not 1 <= number <= len(pages):
            continue
        for line in sorted(pages[number - 1].lines, key=lambda l: l.y0):
            if line.size < min_size and not line.bold:
                continue
            text = _norm(line.text)
            if text == target or (len(text) >= 8 and (text.startswith(target) or target.startswith(text))):
                return line
    return None


def detect_sections(pages: list[Page]) -> list[Section]:
    body = body_font_size(pages)
    printed_to_pdf = {p.printed: p.number for p in pages if p.printed is not None}
    toc = parse_toc(pages)
    toc_pages = {pages[i].number for i in range(len(pages))
                 if any(TOC_TITLE.match(l.text.strip()) for l in pages[i].lines)}
    sections: list[Section] = []
    if toc:
        previous_page = max(toc_pages, default=1) + 1
        for entry in toc:
            mapped = printed_to_pdf.get(entry["printed"]) if entry["printed"] else None
            candidates = [mapped, mapped + 1, mapped - 1] if mapped else list(range(previous_page, len(pages) + 1))
            heading = _find_heading(entry["title"], pages, candidates, body * 1.25)
            if heading is not None:
                sections.append(Section(title=entry["title"], level=entry["level"], page=heading.page,
                                        y=heading.y0, printed=pages[heading.page - 1].printed, found_by="toc"))
                previous_page = heading.page
            elif mapped:
                sections.append(Section(title=entry["title"], level=entry["level"], page=mapped, y=0.0,
                                        printed=entry["printed"], found_by="toc-page"))
                previous_page = mapped
    else:
        lines = [l for p in pages for l in p.lines]
        ocr = sum(l.source == "ocr" for l in lines) > len(lines) / 2
        last_name = None
        for page in pages:
            ordered = sorted(page.lines, key=lambda l: l.y0)
            for i, line in enumerate(ordered):
                text = re.sub(r"\s+", " ", line.text.strip())
                known = KNOWN_HEADING.match(text) if len(text) <= 90 else None
                big = (not ocr and line.size >= body * 1.45 and 3 <= len(text) <= 70 and text[0].isupper()
                       and not text.endswith((".", ",", ";", ":")))
                if not (known or big):
                    continue
                if known and not SECTION_PREFIX.match(text) and _wrapped(line, ordered[:i]):
                    continue  # "...as specified in the" / "Bid Data Sheet." is the end of a sentence, not a heading
                name = known.group(1).lower() if known else _norm(text)
                if name == last_name:
                    continue  # the same heading repeated at the top of the next page
                last_name = name
                sections.append(Section(title=text, level=1, page=page.number, y=line.y0,
                                        printed=page.printed, found_by="heading"))
    sections.sort(key=lambda s: (s.page, s.y))
    for i, s in enumerate(sections):
        s.end_page = sections[i + 1].page if i + 1 < len(sections) else len(pages)
    return sections


def _wrapped(line: Line, before: list[Line]) -> bool:
    """True when the line directly continues the previous line's sentence (close below it, previous line not
    finished with punctuation)."""
    above = [l for l in before if l.y1 <= line.y0 + 2 and l.x1 > line.x0 - 20]
    if not above:
        return False
    prev = max(above, key=lambda l: l.y1)
    close = line.y0 - prev.y1 < 0.8 * (line.y1 - line.y0)
    return close and not prev.text.rstrip().endswith((".", ":", ";", "?", "!"))


def mark_boilerplate(sections: list[Section]) -> None:
    for s in sections:
        title = s.title.lower()
        s.boilerplate = s.boilerplate or any(b in title for b in BOILERPLATE)


def assign_sections(pages: list[Page], sections: list[Section]) -> None:
    """Sets line.section to the title of the section each line falls in."""
    for page in pages:
        for line in page.lines:
            current = None
            for s in sections:
                if (s.page, s.y) <= (line.page, line.y0 + 1):
                    current = s
                else:
                    break
            line.section = current.title if current else None


def section_lines(pages: list[Page], title: str) -> list[Line]:
    """All lines of one section, in reading order."""
    return [l for p in pages for l in sorted(p.lines, key=lambda l: (l.y0, l.x0)) if l.section == title]


def build_paragraphs(pages: list[Page], sections: list[Section]) -> list[Paragraph]:
    boiler = {s.title: s.boilerplate for s in sections}
    paragraphs: list[Paragraph] = []
    current: Paragraph | None = None
    prev: Line | None = None
    for page in pages:
        for line in sorted(page.lines, key=lambda l: (l.y0, l.x0)):
            new = (
                current is None
                or line.section != current.section
                or abs(line.size - prev.size) > 1
                or NUMBERED_START.match(line.text) is not None
                or (line.page == prev.page and abs(line.y0 - prev.y0) <= 3)                 # another column, same row
                or (line.page == prev.page and line.y0 - prev.y1 > 0.8 * line.size)        # blank space between
                or (line.page != prev.page and SENTENCE_END.search(prev.text) is not None)  # page break after a full stop
            )
            if new:
                current = Paragraph(text=line.text, page=line.page, printed=page.printed, section=line.section,
                                    boilerplate=boiler.get(line.section, False), pages=[line.page],
                                    ocr_conf=line.conf)
                paragraphs.append(current)
            else:
                joiner = "" if current.text.endswith("-") else " "
                current.text = f"{current.text}{joiner}{line.text}"
                if line.page not in current.pages:
                    current.pages.append(line.page)
                if line.conf is not None:
                    current.ocr_conf = line.conf if current.ocr_conf is None else min(current.ocr_conf, line.conf)
            prev = line
    return paragraphs
