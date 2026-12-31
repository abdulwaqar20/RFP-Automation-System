# RFP Evaluation Pipeline

Reads a Pakistan government tender (RFP) PDF — digital or scanned — and extracts eligibility criteria, evaluation
criteria with marks, bid rules, securities, dates and required documents, every item with its RFP page. It flags
contradictions for a person to decide, turns the requirements into questions for the company, and gives an
eligibility verdict and estimated technical score from the answers. Design: [plan.md](plan.md).

## Start the app

    pip install -r requirements.txt
    cd frontend && npm install && npm run build && cd ..     # once, and again after changing the frontend
    python -m app

Open **http://127.0.0.1:8000** (only reachable from this PC). Data is kept in `data/` (uploads, answers, company
profile); OCR results are cached in `.cache/`.

The web page is a React + Vite app in `frontend/` with the same Sapphire Consulting Services theme and layout as the
Resume Shortlister; FastAPI serves its build (`frontend/dist`). While changing the frontend, run `python -m app` and
`cd frontend && npm run dev` together and open http://localhost:5173 (it forwards `/api` to the backend).

## Manual test, step by step

1. **Upload** a tender PDF on the Tenders page. Keep "Read scanned pages (OCR)" on for scanned files.
   - Digital PDF (e.g. EPADS): ready in a few seconds.
   - Scanned PDF: ~8–10 s per page the first time (an 80-page scan ≈ 13 min); progress is shown and the page
     refreshes itself. Uploading the same file again is instant (cache).
2. **Questions** — answer them; the verdict tiles and the verdict chip in the tab bar update with every answer.
   - Questions are numbered Q-01, Q-02 … in the order shown: Eligibility, Bid rules, Scored items, Documents.
   - If the tender has lots, each question starts with the lot (`Lot-I:`, `Lot-II:`).
   - Numbers are typed as plain numbers (`150000000` or `150,000,000`); the PKR value is shown under the box.
   - Amber boxes are warnings: unclear RFP wording, contradictions, low OCR confidence. The "Gaps & warnings" tile
     shows only those.
   - "Open page" shows the RFP at the quoted page in a side panel (Esc closes it).
3. **Findings** — everything extracted, with page links; "Needs a human decision" lists conflicts.
4. **Report & files** — download the Markdown report or all data as JSON; see how the document was read.
5. **Save answers to profile** — the next tender then offers these answers as suggestions ("Use this answer").

What to look at while testing: are any eligibility criteria missing? any numbers wrong? any question unclear?
Every finding cites its page, so it can be checked against the PDF quickly.

Questions and numbers are saved when a tender is uploaded. After a code change, delete the tender and upload it
again to see the new questions.

## Verdict and score

- The verdict comes only from the **mandatory** questions. The score never decides it.
  Any mandatory answer No → not eligible; any blank or unclear → needs review; all Yes → eligible.
- If the tender has lots, one eligible lot is enough. The page shows a verdict per lot.
- If no eligibility criteria could be read from the PDF, the verdict is **needs review**.
- The Technical Score is shown per lot on the Tenders list and the tender page as `min–max / total`, with the
  passing marks. Slab questions (years, number of projects) give exact marks. Items judged by a committee give a
  rough range from the answer: ready 60–100% of the marks, partly ready 20–60%, not ready 0.
- A tender awarded on price alone (no technical marks, e.g. SPHF) shows `—`.

## Optional: AI check with the Qwen model

Copy `.env.example` to `.env` and fill in the Colab worker's link and key (see `colab/README.md`), or point it at
the local Ollama. The AI makes yes/no questions more specific and flags ambiguous wording; its suggestions are
validated (no number may be dropped or invented) and the app works the same without it. It never changes marks.

## Command line (no web page)

    python -m rfp_pipeline "path/to/rfp.pdf"     # writes output/<name>.json and output/<name>.report.md

## Tests

    python -m unittest discover -s tests -t .

The tests that use real tenders are skipped when the files are not found:

| Variable | Tender |
|---|---|
| `RFP_CDNS_PDF` | CDNS |
| `RFP_SPHF_PDF` | SPHF |
| `RFP_SPHF_REVISED_PDF` | SPHF (revised) |
| `RFP_HEMIS_PDF` | HEMIS |
| `RFP_PSEB_PDF` | PSEB |

The SPHF test also needs its OCR cache or `RFP_SLOW_TESTS=1`.

## What it understands today

| Document type | How it is read | Example |
|---|---|---|
| Federal EPADS tender (digital) | `EPADS_SBD` profile: Bid Data Sheet, eligibility table, evaluation criteria with marks and slabs (also criteria without numbers) | CDNS P81748, PSEB |
| Bid Data Sheet as "ITB x.y — value" table (Sindh SPPRA, PPRA, World Bank style; scanned or digital) | `BDS_TABLE` profile: BDS values, qualification items a) b) c) … | SPHF PK-SPHF-21-NC-NCB |
| Eligibility table "# \| Criterion \| Requirement \| Evidence" (e.g. in the terms of reference), with any profile | `criteria_table.py`: used when it says it replaces the data sheet's requirements (the replaced items stay in Findings, marked) or when nothing else was found; the Evidence column becomes the document checklist | revised SPHF p.75–76 |
| Marks table "S# \| Evaluation Criteria \| Weightage" with `NN Marks`, one per lot | `marks_table.py`: used only when no technical evaluation was found by the readers above; sub-items and year slabs become scored questions | HEMIS |
| Numbered eligibility items per lot, bid security table | `lot_eligibility.py`: used when no eligibility requirements were found; adds the bid security per lot | HEMIS |
| Forms signed by every bidder (affidavit, integrity pact, undertaking) | `forms.py`: checklist items when the RFP's lists don't already name them; an affidavit with no matching eligibility item also gets a yes/no question | SPHF p.79–80, CDNS p.67 |
| Anything else | General rules only: bid security, validity, deadlines, penalties, uptime …; other requirements listed for review | — |

Where the RFP gives no clear minimum (CDNS eligibility 4: "similar implementation … for at least three (3) years"),
the question stays "needs review" until a reviewer sets the minimum on the question card. The decision is recorded in
the question's history and is not copied to the company profile.

## Layout

| Path | Stage (plan.md) | What it does |
|---|---|---|
| `rfp_pipeline/pdf_reader.py`, `ocr.py` | 1–3 | Page classification (watermarks ignored), positioned lines; OCR of scanned pages with a second reading where a line seems missed |
| `rfp_pipeline/cleaning.py` | 4 | Headers/footers, printed page numbers (PDF pages used when numbering is inconsistent) |
| `rfp_pipeline/structure.py` | 5 | Sections from the table of contents or standard section names, standard text (ITB/GCC), paragraphs |
| `rfp_pipeline/profiles/` | 5–7 | Template readers: `epads.py`, `bds_table.py` |
| `rfp_pipeline/marks_table.py`, `lot_eligibility.py` | 6–7 | Readers for "Weightage / NN Marks" tables and per-lot eligibility items |
| `rfp_pipeline/rules.py`, `normalize.py` | 6, 8 | Keyword categories, facts anywhere in the document; PKR, dates, durations, OCR text repair |
| `rfp_pipeline/pipeline.py` | 8–9 | Fact merging, precedence (data sheet over standard text), conflicts, linking knock-out to scored criteria |
| `rfp_pipeline/questions.py` | 10–13 | Questions (values per FY, counts, yes/no), one question for knock-out + marks; numbers them in display order |
| `rfp_pipeline/llm.py` | 7, 12–13 | Optional AI rewording and ambiguity check, with validation |
| `rfp_pipeline/evaluate.py` | 16 | Status per answer, verdict (per lot), score range, gaps |
| `app/` | 14–17 | FastAPI backend, SQLite storage with answer history, company profile; serves the frontend build |
| `frontend/` | 15 | React + Vite web page (Sapphire theme, as the Resume Shortlister) |
| `colab/` | §2.2 | Colab model worker with API key |