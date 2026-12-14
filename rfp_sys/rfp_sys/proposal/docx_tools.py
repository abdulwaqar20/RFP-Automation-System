"""Word-document helpers: title block, table of contents, page-number footer, TOC page numbers.

The TOC is a real Word TOC field built from the Heading 1 / Heading 2 paragraphs, so Word can
refresh it ("Update field", or Yes at the prompt on opening: the file asks Word to update fields).
When LibreOffice (soffice) and pdftotext are available, fill_toc_pages() also writes the page
numbers into the TOC so that viewers that do not update fields still show them.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor


def _fld(run, kind: str) -> None:
    el = OxmlElement("w:fldChar")
    el.set(qn("w:fldCharType"), kind)
    run._r.append(el)


def _instr(run, text: str) -> None:
    el = OxmlElement("w:instrText")
    el.set(qn("xml:space"), "preserve")
    el.text = text
    run._r.append(el)


def _tab_stop(style, pos_twips: int, leader: str = "dot") -> None:
    """Right-aligned tab with a dot leader, added through python-docx so it lands in the schema position."""
    from docx.enum.text import WD_TAB_ALIGNMENT, WD_TAB_LEADER
    from docx.shared import Twips
    lead = WD_TAB_LEADER.DOTS if leader == "dot" else WD_TAB_LEADER.SPACES
    style.paragraph_format.tab_stops.add_tab_stop(Twips(pos_twips), WD_TAB_ALIGNMENT.RIGHT, lead)


def setup_styles(doc) -> None:
    n = doc.styles["Normal"]
    n.font.name, n.font.size = "Calibri", Pt(11)
    n.paragraph_format.space_after = Pt(6)
    for name, size in (("Heading 1", 18), ("Heading 2", 14)):
        st = doc.styles[name]
        st.font.name, st.font.size, st.font.bold = "Calibri", Pt(size), True
        st.font.color.rgb = RGBColor(0x1F, 0x3A, 0x5F)
        st.paragraph_format.space_before = Pt(18 if name == "Heading 1" else 12)
        st.paragraph_format.space_after = Pt(6)
        st.paragraph_format.keep_with_next = True
    for name, indent in (("TOC 1", 0), ("TOC 2", 0.25)):
        try:
            st = doc.styles[name]
        except KeyError:
            st = doc.styles.add_style(name, 1)
            st.base_style = doc.styles["Normal"]
        st.font.size = Pt(10)
        st.paragraph_format.space_after = Pt(1)
        st.paragraph_format.left_indent = Pt(indent * 72)
        if name == "TOC 1":
            st.font.bold = True
        _tab_stop(st, 9350)


def add_title_block(doc, title: str, subtitle: str, vendor: str) -> None:
    for _ in range(6):
        doc.add_paragraph()
    p = doc.add_paragraph()
    r = p.add_run(title)
    r.bold, r.font.size, r.font.color.rgb = True, Pt(30), RGBColor(0x1F, 0x3A, 0x5F)
    p = doc.add_paragraph()
    p.add_run(subtitle).font.size = Pt(16)
    p = doc.add_paragraph()
    p.add_run(f"Submitted by {vendor}").font.size = Pt(12)
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)


def add_toc(doc, entries: list[tuple[int, str]]) -> None:
    """entries = [(level, heading text)]; one TOC page, then a page break."""
    p = doc.add_paragraph()
    r = p.add_run("Table of Contents")
    r.bold, r.font.size, r.font.color.rgb = True, Pt(18), RGBColor(0x1F, 0x3A, 0x5F)
    for i, (lvl, text) in enumerate(entries):
        para = doc.add_paragraph(style=f"TOC {lvl}")
        if i == 0:
            r0 = para.add_run()
            _fld(r0, "begin")
            r1 = para.add_run()
            _instr(r1, ' TOC \\o "1-2" \\h \\z \\u ')
            _fld(para.add_run(), "separate")
        para.add_run(text)
        para.add_run("\t")
        para.add_run("")                                   # page number, filled in later
        if i == len(entries) - 1:
            _fld(para.add_run(), "end")
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)


def add_footer(doc, text: str) -> None:
    sec = doc.sections[0]
    sec.left_margin = sec.right_margin = Pt(72)
    p = sec.footer.paragraphs[0]
    p.text = ""
    r = p.add_run(f"{text}    |    Page ")
    r.font.size = Pt(9)
    for kind, instr in (("PAGE", " PAGE "), ("NUMPAGES", " NUMPAGES ")):
        if kind == "NUMPAGES":
            t = p.add_run(" of ")
            t.font.size = Pt(9)
        run = p.add_run()
        run.font.size = Pt(9)
        _fld(run, "begin")
        ri = p.add_run()
        _instr(ri, instr)
        _fld(p.add_run(), "separate")
        p.add_run("1").font.size = Pt(9)
        _fld(p.add_run(), "end")


def update_fields_on_open(doc) -> None:
    """Ask Word to refresh the TOC / page fields when the file is opened. The element goes where the Word
    schema puts it (before hdrShapeDefaults / footnotePr / endnotePr / compat), not at the end of settings.xml."""
    settings = doc.settings.element
    zoom = settings.find(qn("w:zoom"))
    if zoom is not None and zoom.get(qn("w:percent")) is None:
        zoom.set(qn("w:percent"), "100")              # python-docx's template omits this required attribute
    if settings.find(qn("w:updateFields")) is None:
        el = OxmlElement("w:updateFields")
        el.set(qn("w:val"), "true")
        for tag in ("w:hdrShapeDefaults", "w:footnotePr", "w:endnotePr", "w:compat"):
            nxt = settings.find(qn(tag))
            if nxt is not None:
                nxt.addprevious(el)
                break
        else:
            settings.append(el)


# ------------------------------------------------------------- page numbers
def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def render_pdf(docx_path: Path, out_dir: Path) -> Path | None:
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        return None
    try:
        subprocess.run([exe, "--headless", "--convert-to", "pdf", "--outdir", str(out_dir), str(docx_path)],
                       check=True, capture_output=True, timeout=240)
    except Exception:
        return None
    pdf = out_dir / (docx_path.stem + ".pdf")
    return pdf if pdf.exists() else None


def page_texts(pdf: Path) -> list[str] | None:
    exe = shutil.which("pdftotext")
    if exe:
        out = subprocess.run([exe, "-layout", str(pdf), "-"], capture_output=True, timeout=120)
        return out.stdout.decode("utf-8", "replace").split("\f")
    try:
        import fitz                                    # PyMuPDF (in requirements.txt)
        return [pg.get_text() for pg in fitz.open(pdf)]
    except Exception:
        return None


def heading_pages(pdf: Path, headings: list[str]) -> dict[str, int] | None:
    pages = page_texts(pdf)
    if not pages:
        return None
    comp = [_compact(p) for p in pages]
    toc_pages = [i for i, p in enumerate(pages) if "tableofcontents" in comp[i]
                 or len(re.findall(r"\.{8,}", p)) >= 5]
    start = (max(toc_pages) + 1) if toc_pages else 0
    out, cur = {}, start
    for h in headings:
        key = _compact(h)
        for i in range(cur, len(pages)):
            if key in comp[i]:
                out[h] = i + 1
                cur = i
                break
    return out


def fill_toc_pages(docx_path: Path) -> int:
    """Render the DOCX, find each heading's page, write it into the TOC. Returns entries filled."""
    import docx
    d = docx.Document(str(docx_path))
    toc = [p for p in d.paragraphs if p.style.name in ("TOC 1", "TOC 2")]
    if not toc:
        return 0
    headings = [p.text.split("\t")[0] for p in toc]
    with tempfile.TemporaryDirectory() as tmp:
        pdf = render_pdf(docx_path, Path(tmp))
        pages = heading_pages(pdf, headings) if pdf else None
    if not pages:
        return 0
    n = 0
    for p, h in zip(toc, headings):
        if h in pages:
            for r in p.runs:
                if r.text == "" and r._r.find(qn("w:fldChar")) is None and r._r.find(qn("w:instrText")) is None:
                    r.text = str(pages[h])
                    n += 1
                    break
    d.save(str(docx_path))
    return n