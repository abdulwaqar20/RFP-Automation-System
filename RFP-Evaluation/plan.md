# RFP Evaluation Pipeline — Design Document

**Status:** Draft v2 (design only, no implementation yet)
**Last updated:** 2026-11-26
**Target:** Pakistan government tenders (federal & provincial) · Currency: PKR · LLM: self-hosted Qwen 14B via Cloudflare

---

## 1. Overview

### 1.1 Problem
RFPs (Requests for Proposal) are long (often 100–300+ pages), inconsistently formatted, partly scanned, and spread across multiple files (main document, annexures, corrigenda). A bid team has to read all of it to answer one critical question first:

> **"Are we eligible to bid — and if so, how well will we score?"**

Doing this manually is slow and error-prone. Missing a single mandatory criterion can get a bid disqualified.

### 1.2 Goal
Build a pipeline that:
1. Ingests an RFP (one or more PDFs).
2. Extracts every eligibility criterion, evaluation criterion, weightage, mandatory document and key condition — with exact page references.
3. Converts each requirement into a short, clear question for a company manager.
4. Collects the manager's answers (or pre-fills them from a saved company profile).
5. Produces an **eligibility verdict**, a **gap list**, an **estimated technical score**, and a **document checklist**.
6. Saves answers to a company profile so future RFPs need less manual input.

### 1.3 Users
| User | What they do |
|---|---|
| **Bid / proposal coordinator** | Uploads RFP files, monitors processing, reviews extracted findings |
| **Company manager** | Answers the generated questions |
| **Management / decision maker** | Reads the final report, makes the bid / no-bid decision |

### 1.4 In scope (v1)
- **Pakistan government tenders** — federal (PPRA, EPADS) and provincial (SPPRA Sindh, PPRA Punjab, KPPRA, BPPRA)
- PDF input (digital, scanned, mixed) — **scanned is the common case** (sample bidding documents are 100% scanned)
- English-language RFPs (Urdu passages detected and flagged, not extracted, in v1)
- Extraction, classification, question generation, answer collection, eligibility verdict, report
- Company profile storage and reuse

### 1.5 Out of scope (v1)
- Writing the actual proposal / bid response
- Financial bid pricing
- Non-PDF inputs (Word, Excel, emails) — planned for later
- Non-English RFPs — planned for later

---

## 2. Key Decisions

| # | Decision | Choice in this design | Status |
|---|---|---|---|
| D1 | Extraction only, or extraction + company matching? | **Extraction + matching** (via manager questions and company profile) | Decided |
| D2 | Answer format | **Rich answer types** (Yes / No / Partial / Unsure / N/A, plus value-type answers for numeric criteria) | Proposed |
| D3 | LLM hosting | **Self-hosted Qwen 14B, exposed through Cloudflare.** Kept behind one interface so the model can be swapped later. See §2.1 | Decided |
| D4 | Extraction approach | **Hybrid** — rules for high-recall candidate detection, LLM for classification and structuring | Proposed |
| D5 | Human review | **Mandatory** — no verdict is final without a human reviewing findings and answers | Decided |
| D6 | Currency / locale | **PKR**; Pakistan number formats (Million, Lakh, Crore); **financial year = 1 July – 30 June** (e.g. FY 2025-26). Kept configurable | Decided |
| D7 | Target tenders | **Pakistan government tenders** (federal + provincial procurement rules) | Decided |

### 2.1 LLM setup and its consequences for the design

The LLM is a **14B-parameter Qwen model, self-hosted, reached through Cloudflare**. This is good for privacy (RFP text and company answers stay on our infrastructure) but a 14B model is much weaker than large cloud models, and the Cloudflare layer adds its own limits. The design accounts for this:

| Constraint | Design response |
|---|---|
| A 14B model makes more mistakes on long, complex text | Send **small, focused inputs**: one clause / one table row / one finding per call, never whole sections |
| Context window is **16,384 tokens** as the server is configured (shared by input + output) | Clause-level chunks (Stage 10) keep each call well under the limit; warn when a prompt approaches it |
| Less reliable at producing valid structured output | Use the server's **JSON / schema-constrained output** mode; validate every response; retry once, then fall back to rule-only result + flag |
| More likely to drop numbers or qualifiers | Rules extract numbers/dates **first**; the LLM structures them, and Stage 8 / Stage 13 check that nothing was lost |
| Output consistency | Low temperature; if the model is later switched to Qwen3, disable "thinking" mode (Qwen2.5 has none) |
| **Cloudflare proxy closes requests that send no response for ~100 seconds** (HTTP 524) | Keep each request short; use **streaming** responses; set client-side timeouts and retries |
| One GPU server = limited parallel requests (**2 at a time** as configured) | Request queue with a fixed concurrency limit of 2; 250-page RFP processed as a background job |
| Endpoint must not be open to the internet | Protect with an API key or Cloudflare Access; credentials stored in environment config, never in code or documents |
| Rules must do more of the work than with a large model | Rule library (Appendix A) is a first-class component, not a fallback |

**Known setup (same as the existing Resume Analyzer project, `D:\Workspace\Resume_Analyzer_htpasswd`):**
| Item | Value |
|---|---|
| Model | `qwen2.5:14b` (≈9 GB weights) |
| Serving | Ollama, OpenAI-compatible API (`/v1`) |
| **Host (chosen)** | **Google Colab T4 worker + Cloudflare quick tunnel** (`*.trycloudflare.com`). The model is cached on the user's Google Drive (account *themuzammilfather*, folder `MyDrive/resume_model_worker`), so it is not downloaded again. Uses the existing `Colab_Model_Worker.ipynb` from the Resume Analyzer |
| Alternative host | Local GPU server — RTX 4000 Ada 20 GB (same Ollama settings) |
| Context length | 16,384 tokens |
| Parallel requests | 2 |
| Output | JSON mode on; streaming on for the tunnel |
| Fallback | The existing project also has a cloud provider option (NVIDIA API) — **not used here** unless explicitly approved, because RFP data would leave our infrastructure |

**Reuse:** the Resume Analyzer's LLM client already solves streaming through the tunnel, JSON-mode replies, retries, fallback models and concurrency limits. The RFP pipeline should reuse the same approach and configuration style rather than rebuild it.

### 2.2 Running on the Colab worker — how the pipeline copes

**How it is used:** open the Colab notebook (signed in as *themuzammilfather*) → Run all → it mounts Drive, loads `qwen2.5:14b` onto the T4, opens a Cloudflare link and prints `WORKER READY` with the URL → paste that URL into the pipeline's settings.

| Colab / tunnel limitation | Design response |
|---|---|
| **The URL changes every time the worker starts** | URL is a runtime setting (entered in the app's settings screen or config), not hard-coded; changing it needs no rebuild. Health check shows "LLM worker: online / offline" |
| **Session ends** (free tier: ~90 min idle, 12 h max) or the tab is closed | **Only the LLM stages depend on the worker.** Part A (PDF reading, OCR, cleaning, sections, rule-based detection) runs locally and never waits for Colab |
| Worker disappears in the middle of a job | Every LLM result is **saved as soon as it arrives** (checkpointing). On reconnect the job **resumes** from where it stopped instead of starting over. Jobs show "Paused: LLM worker offline" |
| Starting a job when the worker is down | Health check before LLM stages; the job waits in the queue with a clear message instead of failing |
| Cloudflare drops requests with no response for 100 s | Streaming responses (already solved in the Resume Analyzer client) |
| T4 is slower than the local server; 2 requests at a time | Small inputs; question count per RFP is low (15–50), so a full RFP still takes minutes, not hours |
| A quick-tunnel link has no password of its own | **Done:** the RFP worker (`colab/RFP_Model_Worker.ipynb`) puts an **API-key gate** (`colab/auth_proxy.py`) in front of Ollama; the link points at the gate, Ollama is reachable only inside Colab. Key kept on Drive (`MyDrive/rfp_model_worker/api_key.txt`), so only the link changes per session. See `colab/README.md` |
| Same worker also serves the Resume Analyzer | Both apps share the 2 slots. Acceptable while usage is light; if both run heavily, start a second worker (a separate Colab session reusing the same Drive model cache — no second download) |
| RFP text travels to Google Colab | Government tender documents are generally public, but **company answers and profile data are not** — they never go to the LLM; only RFP text does |

**Model choice on this worker:** `qwen2.5:14b` for all LLM stages initially. An 8B model (e.g. `qwen3:8b`, thinking off) may be tested for the question-writing step only (§2.3). 1B models are not suitable.

### 2.3 Model size per stage
| Stage | Task difficulty | Model |
|---|---|---|
| 7 — Classification & field extraction | Medium | 14B |
| 11 — Requirement splitting | Hard | 14B |
| Ambiguity detection | Hard | 14B |
| 12 — Question writing | Easy (one clean requirement → one question) | **Templates first**; LLM (14B, or 8B if testing shows equal quality) only for requirements that don't fit a template |

Decision rule: test 14B vs 8B on the CDNS requirements (§18.4); measure numbers preserved, qualifiers preserved, valid JSON, ambiguities flagged. Use 8B only where it matches 14B.

---

## 3. High-Level Architecture

```
 ┌──────────────────────────────────────────────────────────────────────┐
 │                     PART A — DOCUMENT UNDERSTANDING                  │
 │                                                                      │
 │  [1] Ingestion ─► [2] Page Classification ─► [3] Text & Table        │
 │                                                  Extraction          │
 │                                                     │                │
 │  [5] Document Structuring ◄── [4] Cleaning ◄────────┘                │
 │        │                                                             │
 │        ▼                                                             │
 │  [6] Candidate Detection ─► [7] Classification & Field Extraction    │
 │                                                     │                │
 │  [9] Merge, Dedupe, Amendments ◄── [8] Normalization & Validation    │
 └────────┬─────────────────────────────────────────────────────────────┘
          │  Findings (structured, with page references)
          ▼
 ┌──────────────────────────────────────────────────────────────────────┐
 │                     PART B — QUESTION GENERATION                     │
 │                                                                      │
 │  [10] Clause-level Chunking ─► [11] Requirement Splitting            │
 │                                         │                            │
 │  [13] Question Validation ◄── [12] Question Generation               │
 └────────┬─────────────────────────────────────────────────────────────┘
          │  Validated questions
          ▼
 ┌──────────────────────────────────────────────────────────────────────┐
 │                     PART C — ANSWERS & DECISION                      │
 │                                                                      │
 │  [14] Pre-fill from Company Profile ─► [15] Manager Review Screen    │
 │                                                    │                 │
 │  [17] Save to Company Profile ◄── [16] Eligibility Decision & Report │
 └──────────────────────────────────────────────────────────────────────┘
```

**Core principle — traceability:** every piece of data, from the first extracted word to the final verdict, carries its source: file, PDF page index, printed page number, clause number and position on the page. Nothing is shown to a user without a link back to the original text.

---

## 4. Part A — Document Understanding

### Stage 1 — Ingestion

**Purpose:** Accept the RFP package and register it as one "RFP job".

**Input:** One or more PDF files uploaded by the coordinator.

**Behaviour:**
- Coordinator tags each file with a **role**:
  - `main` — the main RFP document
  - `annexure` — attachments, forms, schedules
  - `corrigendum` — amendments / addenda (with issue date)
  - `clarification` — pre-bid query responses
- Each file is fingerprinted (hash). If the same file was already processed, cached results are reused.
- Basic checks: file is a valid PDF, not password-protected, within size limits.
- Processing runs as a **background job** (250 pages with OCR can take minutes). The user sees progress per stage.

**Output:** RFP job record + stored files + list of pages to process.

**Edge cases:**
- Encrypted / password PDF → ask the user for the password or reject with a clear message.
- Corrupted PDF → attempt repair; if it fails, report which pages are unreadable.
- Corrigendum uploaded later (after the first run) → triggers re-processing of affected findings only (see Stage 9).

---

### Stage 2 — Page Classification

**Purpose:** Decide how each page should be read, instead of OCR-ing everything.

**Each page is labelled as:**
| Label | Meaning | Handling |
|---|---|---|
| `digital` | Has a usable text layer | Native text extraction only |
| `scanned` | Image only, no / unusable text layer | OCR only |
| `mixed` | Text layer + embedded images containing text (e.g. scanned table, signed form) | Native extraction + OCR on image regions only |

**Signals used:**
- Amount of extractable text on the page
- Ratio of image area to page area
- Text quality check (garbage characters, broken encoding → treat as scanned)

**Output:** Per-page label and the list of image regions that need OCR.

---

### Stage 3 — Text & Table Extraction

**Purpose:** Get all text and tables out of every page, **with structure and position preserved**.

**Tools (suggested):**
- **PyMuPDF** — native text with font size, bold/italic, position (bounding boxes); native table detection; PDF bookmarks / outline.
- **RapidOCR** — text on scanned pages and image regions.
- **RapidTable** (or equivalent table-structure recognizer) — table rows/columns on scanned pages.

**Key rule:** Tables are extracted **here**, as tables — not later from flattened text. Evaluation criteria and weightages are almost always in tables; flattening them loses which score belongs to which criterion.

**Output per page:** an ordered list of **blocks**, each with:
- Type: paragraph / heading candidate / list item / table / table cell
- Text
- Font info (size, bold) where available
- Bounding box (position on page)
- Source: `native` or `ocr` + OCR confidence
- File, PDF page index, and detected printed page number

---

### Stage 4 — Cleaning

**Purpose:** Remove noise so later stages match real content, not junk.

**Operations:**
- **Header/footer removal** — detect text that repeats at the same position across many pages ("Tender No. ABC/2026 — Page 4 of 250") and remove it. Use it to capture the **printed page number** before removing.
- **Reading order fix** — handle multi-column layouts and side boxes.
- **Cross-page joining** — join sentences and list items broken by a page break; also join tables that continue onto the next page (repeated header row).
- **Hyphenation & whitespace fix** — "require-\nments" → "requirements".
- **Justified-text repair** — some generated PDFs (EPADS) emit justified lines as one word per line ("Responses \n to \n requests …"); these must be rejoined into normal sentences.
- **Glued-word repair** — words merged at line wraps inside table cells ("indicatingthat", "AIrelated", "thatsuffice"). Use a dictionary-based word splitter, otherwise keyword rules miss them (e.g. "AI related" never matches "AIrelated").
- **OCR correction** — common OCR confusions in numbers (O/0, l/1, S/5) flagged where they appear in amounts or dates.

**Output:** Clean, ordered blocks — still with their original page references (a joined sentence keeps references to **both** pages).

---

### Stage 5 — Document Structuring

**Purpose:** Build a section tree so every block knows **where it sits** in the document. Context matters: "5 years experience" under *Eligibility* is a pass/fail requirement; under *Technical Evaluation* it may only earn marks.

**Signals combined:**
1. PDF bookmarks / outline (most reliable when present)
2. Table of contents page (parse titles + page numbers)
3. Font size and boldness relative to body text
4. Numbering patterns: `1.`, `3.2.1`, `Clause 4`, `Section II`, `Annexure-B`, `Schedule 3`, `Form T-2`
5. Common RFP heading vocabulary (Eligibility Criteria, Pre-Qualification, Instructions to Bidders, Evaluation Methodology, etc.)

**Document profiles (template awareness):**
Pakistan government tenders mostly follow a few **standard bidding document (SBD) templates**. Federal tenders published through EPADS all share the same skeleton (see §18). The pipeline first detects which template a document follows:
| Profile | Detected by | Benefit |
|---|---|---|
| `EPADS_SBD` (federal) | Footer "e-Pak Acquisition and Disposal System (EPADS) generated document", section names, "BDS Clause Number N" | Known section list, known table formats, known boilerplate → very accurate extraction |
| `SPPRA_SBD` (Sindh), `PPRA_PUNJAB`, `KPPRA`, … | Added as samples arrive | Same |
| `GENERIC` | Fallback | Generic heading detection |

For a known profile:
- **Boilerplate is recognized** — e.g. the Instructions to Bidders (ITB) text is the same across EPADS tenders. It is still indexed (some rules there matter, such as "no original bid security before deadline → disqualified"), but it is de-prioritized so generic clauses ("bid may be rejected…") don't flood the findings.
- **Tender-specific sections are targeted** — BDS, Eligibility Criteria, Evaluation Criteria, Required Services, Annexures — where the real requirements live.

**Also detected here:**
- **Cross-references** — "as per Annexure-C", "refer Clause 4.2", "in the format given in Form F-3". These are stored as links between sections so a finding can pull in referenced content.

**Output:** Section tree (title, number, level, page range) + each block linked to its section + cross-reference links.

---

### Stage 6 — Candidate Detection (Rule-based, High Recall)

**Purpose:** Find **every** passage that *might* be relevant. At this stage it is better to catch too much than to miss something.

**Methods:**
- **Section filter** — blocks inside sections whose titles match relevant vocabulary (eligibility, qualification, evaluation, criteria, scoring, marks, bid security, documents required, disqualification, etc.).
- **Keyword & phrase lists** — e.g. "shall have", "must possess", "minimum", "at least", "not less than", "should have executed", "mandatory", "will be rejected", "marks", "weightage", "%", "EMD", "bid security", "turnover", "net worth", "ISO", "certificate", "registered", "blacklisted".
- **Regex patterns** — amounts with currency, percentages, durations ("last 3 financial years"), counts ("at least two projects"), dates.
- **spaCy** — sentence segmentation, detecting modal verbs (shall/must/should), numbers, money, dates and organisation names.
- **Tables** — any table containing columns like "Criteria", "Marks", "Weightage", "Max Score", "Documents Required" is a candidate as a whole.

**Output:** Candidate passages, each with: text, section path, page references, which rules fired, and a rule score.

**Note:** Keyword/pattern lists are stored as **configuration**, not hard-coded, so they can grow as new RFP styles are seen. The starting vocabulary for Pakistan government tenders is in **Appendix A**.

---

### Stage 7 — Classification & Field Extraction

**Purpose:** For each candidate, decide **what it is** and pull out its structured fields.

**Approach (hybrid):**
1. Rules give a first guess (from section + keywords).
2. LLM confirms/corrects the category and extracts fields, using only the candidate text + its section heading + any cross-referenced text.
3. If rules and LLM disagree → lower confidence → flagged for review.

**Category taxonomy:** see §6.

**Fields extracted (where applicable):**
- Category
- Mandatory vs scored vs informational
- Requirement summary (short, faithful)
- Threshold values (amount, count, duration, percentage)
- Time window ("last 3 FY", "in the last 7 years")
- Conditions / qualifiers ("in India", "single order", "completed projects only", "JV allowed / not allowed")
- Evidence / document required ("CA-certified balance sheet", "work completion certificate")
- Marks / weightage (for scored criteria), including sub-criteria and scoring slabs
- Consequence of non-compliance ("bid will be rejected")

**Output:** **Findings** — structured records, each linked to source text and page references.

---

### Stage 8 — Normalization & Validation

**Purpose:** Make values comparable and catch extraction mistakes.

**Normalization:**
- **Money (PKR)** — all notations converted to one numeric PKR value: "PKR 1.8 M", "Rs. 1,800,000/-", "Rs.1.8 Million", "18 Lac", "18 Lakh", "0.18 Crore", "PKR 150 Million", "Rs. 150M" (note the "/-" suffix and Lac/Lakh/Crore units common in Pakistani documents). Amounts in USD or other currencies are kept in their own currency and flagged.
- **Percentages of a value** — e.g. "performance guarantee 5% of contract value", "bid security 2% of bid price" stored as percentage + base, since the base is unknown at extraction time.
- **Durations / time windows** — "last three financial years" converted to concrete Pakistani FYs (1 July – 30 June) based on the bid submission date, e.g. submission in Oct 2026 → FY 2023-24, 2024-25, 2025-26 (or as the RFP defines; RFP definition always wins).
- **Dates** — all formats converted to one standard date format.
- **Percentages & marks** — numeric.

**Validation checks:**
- Technical evaluation weightages / max marks **add up** to the stated total (e.g. 100). If not → something is missing or misread → flag.
- Technical/financial split adds up (e.g. 70/30 QCBS).
- Every numeric threshold in the finding actually appears in the source text.
- Dates are logical (submission deadline after issue date, etc.).
- OCR-sourced numbers with low OCR confidence → flagged.

**Output:** Normalized findings + validation flags.

---

### Stage 9 — Merge, Deduplicate & Apply Amendments

**Purpose:** One clean list where every real requirement appears exactly once, and the latest version wins.

**Merge, don't delete:**
- RFPs repeat requirements (data sheet, detailed clause, annexure form). Near-duplicates are detected by text similarity + same category + same threshold values.
- Duplicates are **merged** into one finding that keeps **all** page references.
- If "duplicates" have **different values** (e.g. turnover ₹50M on page 12, ₹40M on page 87) → **conflict**, flagged for human review — never silently merged.

**Precedence rules within one RFP (Pakistan SBDs):**
- BDS prevails over ITB (stated explicitly in EPADS BDS: "Whenever there is a conflict, the provisions herein shall prevail over those in ITB").
- SCC prevails over GCC.
- Addendum / corrigendum prevails over everything it amends.
- Where no rule says which source wins (e.g. BDS vs an Annexure) → **conflict flag, human decides**. Example from CDNS: the bid security appears three different ways (§18.3).

**Amendments (corrigenda / clarifications):**
- Amendment documents are processed through the same pipeline.
- Each amendment clause is matched to the original clause it modifies (by clause number reference and text similarity).
- The original finding is marked **superseded**; the new one is **active**, with a link back to both sources.
- Amendments are applied in order of issue date.

**Prioritization (ordering of the final list):**
1. Mandatory eligibility criteria (knock-out)
2. Mandatory documents / forms
3. Scored evaluation criteria (by marks, highest first)
4. Key dates & commercial conditions
5. Informational items

Within each group, low-confidence / flagged items surface first so they get reviewed.

**Output:** Final findings list (Part A result) — also exportable on its own as JSON / report.

---

## 5. Part B — Question Generation

### Stage 10 — Clause-level Chunking

**Purpose:** Prepare clean, meaningful units for the LLM.

**Rules:**
- Chunk by **meaning, not by token count**: one clause, one numbered point, one table row (with its header row), or one finding.
- Every chunk carries **context**: section path (e.g. "Section 3 › Eligibility Criteria › 3.2 Financial"), the table header for table rows, and any cross-referenced text.
- Every chunk carries **source metadata**: finding ID(s), file, page index, printed page, clause number.
- Chunks are stored so questions can always be traced back.

---

### Stage 11 — Requirement Splitting

**Purpose:** One chunk can contain several requirements. Each needs its own question.

**Example:**
> "The bidder must have an average annual turnover of 50 million in the last 3 financial years, a valid ISO 27001 certificate, and must have completed at least 2 similar projects."

becomes three **atomic requirements**:
1. Average annual turnover ≥ 50 million (last 3 FY)
2. Valid ISO 27001 certificate
3. ≥ 2 completed similar projects

**Behaviour:**
- LLM lists atomic requirements in the chunk, each with its own thresholds and conditions.
- Shared conditions (e.g. "in the last 7 years" applying to all items) are copied to each requirement.
- Atomic requirements that match an existing one (same requirement from a duplicate source) are merged.

---

### Stage 12 — Question Generation

**Purpose:** Turn each atomic requirement into a clear question the manager can answer quickly and correctly.

**Question types:**
| Type | When used | Example |
|---|---|---|
| `yes_no` | Qualitative requirement | "Does the company hold a valid ISO 27001 certificate?" |
| `numeric` | Single number threshold | "What is the company's current net worth?" |
| `numeric_series` | Value per year | "What was the annual turnover for FY 2023-24, 2024-25 and 2025-26?" |
| `count` | Number of items | "How many similar projects has the company completed in the last 7 years?" |
| `list` | Items with details | "List similar projects: client, value, completion date." |
| `document` | Proof needed | "Upload the CA-certified balance sheets for the last 3 years." |
| `text` | Anything else | "Describe any pending litigation against the company." |

**Rule — ask for values, not judgments, where possible.** For numeric criteria, the system asks for the actual value and compares it to the threshold itself. This avoids the manager misreading the threshold or rounding up.

**Answer options (for every question):**
- **Yes / value provided**
- **No**
- **Partial** (with comment)
- **Unsure / need to check** (can assign to another person)
- **Not applicable** (with reason)
- Optional comment and optional document attachment

**Each question record contains:**
- Question text (short, plain language)
- Question type
- Linked requirement + finding
- **Original RFP text (verbatim)**
- File, page, printed page, clause number
- Category, mandatory/scored flag, marks (if scored)
- Threshold and conditions (for automatic comparison)
- Priority order

**LLM instructions (principles, not prompts):**
- Use only the given text; never add requirements that are not there.
- Keep every number, date, unit and qualifier.
- Plain language, one requirement per question.
- If the text is ambiguous, say so (flag) instead of guessing.

---

### Stage 13 — Question Validation

**Purpose:** Catch LLM mistakes before a manager sees the question.

**Automatic checks:**
- **Number/date preservation** — every number, date and unit in the requirement appears in the question or its threshold fields.
- **Qualifier preservation** — key qualifier words in the source ("single", "only", "not", "in India", "completed", "valid", "minimum") are reflected.
- **No invention** — question does not contain values absent from the source.
- **Duplicate questions** — near-identical questions merged.
- **Type consistency** — numeric requirement must not become a plain yes/no question.

Any failed check → question flagged "needs review" (shown with a warning, or regenerated once and re-checked).

**Output:** Validated question set, ordered by priority.

---

## 6. Category Taxonomy

Defined **before** building rules or prompts — it drives every stage.

| Code | Category | Mandatory / Scored | Examples |
|---|---|---|---|
| `ELIG_LEGAL` | Legal & registration eligibility | Mandatory | SECP registration, NTN, active taxpayer (FBR ATL), sales tax registration, PSEB registration, years in operation in Pakistan, not blacklisted |
| `ELIG_FIN` | Financial eligibility | Mandatory | Minimum turnover (PKR), net worth, value of similar work done, bank statements |
| `ELIG_TECH` | Technical / experience eligibility | Mandatory | Similar projects (count, value, still running for N months), years of experience |
| `ELIG_STAFF` | Staff / team eligibility | Mandatory | Minimum number of full-time staff, qualifications (e.g. CS degree), key personnel |
| `ELIG_CERT` | Certifications & accreditations | Mandatory | ISO, CMMI, PEC registration, OEM / manufacturer authorization |
| `ELIG_STRUCT` | Bidder structure | Mandatory | JV/consortium allowed or not, subcontracting limits, local office / presence |
| `EVAL_TECH` | Technical evaluation criteria | Scored | Experience marks, team size marks, financial strength marks, methodology, CVs, **demos / presentations** |
| `EVAL_METHOD` | Evaluation methodology | Informational | Single Stage Two Envelope, QCBS / least-cost / most advantageous bid, tech:financial ratio (e.g. 60/40), passing marks |
| `EVAL_FIN` | Financial evaluation | Informational / Scored | Price formula, financial score calculation, price parts (e.g. lump sum + day rates) |
| `TECH_COMPLIANCE` | Technical must-haves (scope requirements) | Mandatory (compliance) | Hosting location, DR site, uptime %, security (LDAP, MFA), integrations, data residency, language support |
| `BID_RULES` | Bid submission rules | Mandatory | Submission mode (EPADS online / hard copy), bid validity (e.g. 180 days), no alternative bids, price currency fixed in PKR, envelope / password rules |
| `DOC_REQ` | Mandatory documents & forms | Mandatory | Bid form, affidavits (non-blacklisting), integrity pact, power of attorney, audited accounts, certificates |
| `SECURITY` | Bid security / guarantees | Mandatory | Bid security amount (PKR) and form (pay order / bank guarantee / hard copy), performance guarantee % |
| `DATES` | Key dates & deadlines | Informational | Pre-bid meeting, query deadline, submission date & time, opening time, signing period |
| `DISQUAL` | Disqualification / rejection clauses | Mandatory | "Bid will be rejected if…", non-responsive conditions |
| `COMMERCIAL` | Commercial terms & penalties | Informational | Payment terms, liquidated damages (e.g. 0.1%/day up to 10%), SLA penalties, contract duration, extension options |
| `OTHER` | Other relevant conditions | Informational | Anything relevant that does not fit above |

The taxonomy is configuration and can be extended per industry.

---

## 7. Part C — Answers & Decision

### Stage 14 — Pre-fill from Company Profile

**Purpose:** Don't ask what we already know.

- Each question is matched to company profile fields (e.g. "annual turnover per FY", "certifications", "project list").
- If a value exists **and is still valid**, the answer is pre-filled and marked **"from profile — please confirm"**.
- **Staleness rules:** certificates have expiry dates; financial figures are tied to a specific FY; project lists have dates. Expired or out-of-window data is **not** pre-filled.
- The manager only needs to confirm pre-filled answers and answer the rest.

---

### Stage 15 — Manager Review Screen

**Purpose:** Let the manager answer quickly while being able to check the source.

**Layout (concept):**
```
┌───────────────────────────────────────────────────────────────────────────┐
│ RFP: Smart City Network Upgrade        Progress: 14 / 38 answered         │
│ Filter: [All] [Mandatory] [Scored] [Unanswered] [Flagged]                 │
├──────────────────────────────────────┬────────────────────────────────────┤
│ Q5  MANDATORY · Financial eligibility│  SOURCE  (Main RFP · p.23 · cl 3.2)│
│                                      │                                    │
│ What was the company's annual        │  "The bidder shall have an average │
│ turnover in each of these years?     │  annual turnover of not less than  │
│                                      │  50 million in the last three      │
│ FY 2023-24  [            ]           │  financial years ending 31.03.2026"│
│ FY 2024-25  [            ]           │                                    │
│ FY 2025-26  [            ]           │  [ Open page 23 with highlight ]   │
│                                      │                                    │
│ Requirement: average ≥ 50 million    │  Also mentioned: p.7 (data sheet), │
│ Status: — not yet evaluated —        │  p.142 (Form F-2)                  │
│                                      │                                    │
│ ( ) Provide values  ( ) No           │                                    │
│ ( ) Partial  ( ) Unsure  ( ) N/A     │                                    │
│ Comment: [                       ]   │                                    │
│ Attach proof: [Upload]               │                                    │
│ Assign to: [Finance team ▾]          │                                    │
│                         [Save] [Next]│                                    │
└──────────────────────────────────────┴────────────────────────────────────┘
```

**Features:**
- Mandatory (knock-out) questions shown first.
- **Early warning:** as soon as a mandatory criterion is answered "No" or its value fails the threshold, a banner shows "Not eligible on: Q5 — Financial turnover" (the manager can still continue).
- Live status per question: **Met / Not met / Partial / Unknown**.
- Questions can be assigned to colleagues (finance, HR, legal).
- Coordinator can also edit or reject extracted findings/questions (e.g. false positives).
- Every answer change is logged (who, when, old value, new value).

---

### Stage 16 — Eligibility Decision & Report

**Per mandatory criterion:**
| Answer state | Status |
|---|---|
| Value meets threshold / Yes | **Met** |
| Value below threshold / No | **Not met** |
| Partial | **Partially met** → needs review |
| Unsure / unanswered | **Unknown** |
| N/A (with reason) | **Not applicable** (reviewer must confirm) |

**Overall verdict:**
- **Not eligible** — any mandatory criterion is *Not met*
- **Needs review** — no *Not met*, but at least one *Unknown* / *Partially met* / unconfirmed N/A
- **Eligible** — all mandatory criteria *Met* or confirmed *Not applicable*

**Scored criteria → estimated technical score:**
- For each scored criterion, apply the RFP's scoring slabs to the answers (e.g. "2 projects = 10 marks, 3–4 = 15, 5+ = 20").
- Show **estimated score**, **maximum possible**, and the **minimum qualifying score** (if stated).
- Where the answer is unknown, show a range (min–max).

**Report contents:**
1. Summary: RFP title, issuer, key dates, verdict, estimated technical score
2. **Gap list** — every *Not met* / *Partially met* criterion, with source reference and what is missing
3. **Mandatory criteria table** — criterion, requirement, our answer, status, page reference
4. **Scored criteria table** — criterion, max marks, our estimate, page reference
5. **Document checklist** — every document/form to submit, whether we have it, page reference
6. **Key dates**
7. **Flags** — conflicts, low-confidence findings, unresolved items
8. **Amendment log** — what changed due to corrigenda

**Formats:** JSON (machine-readable), Excel compliance matrix, PDF/HTML report.

---

### Stage 17 — Save to Company Profile

- Confirmed answers are written back to the company profile, with: value, date, source RFP, who confirmed it, expiry/validity.
- Uploaded proof documents are stored and linked.
- Next RFP → Stage 14 pre-fills more automatically. Over time, most eligibility checks become automatic and the manager only handles new or changed items.

---

## 8. Data Model (Conceptual)

| Entity | Key contents | Links |
|---|---|---|
| **RFP Job** | Title, issuer, reference number, status, created by, dates | Has many Files |
| **File** | Role (main/annexure/corrigendum/clarification), issue date, hash | Belongs to RFP Job; has many Pages |
| **Page** | PDF index, printed number, type (digital/scanned/mixed) | Has many Blocks |
| **Block** | Type, text, bounding box, source (native/OCR), OCR confidence | Belongs to Page and Section |
| **Section** | Number, title, level, page range | Tree (parent/children); cross-reference links |
| **Finding** | Category, mandatory/scored, fields, thresholds, confidence, status (active/superseded/rejected), flags | Many source references (Blocks/Pages) |
| **Requirement** | Atomic requirement text, threshold, conditions | Belongs to Finding(s) |
| **Question** | Text, type, priority, validation flags | Belongs to Requirement |
| **Answer** | Option, value(s), comment, attachments, answered by, timestamp, status | Belongs to Question; full history kept |
| **Company Profile Item** | Field, value, period/validity, proof document, last confirmed | Reused across RFP Jobs |
| **Evaluation Result** | Verdict, per-criterion statuses, estimated score, gaps | Belongs to RFP Job |

### 8.1 Example finding (illustrative data shape)
```json
{
  "finding_id": "F-0042",
  "category": "ELIG_FIN",
  "type": "mandatory",
  "summary": "Average annual turnover of at least PKR 50 million in the last 3 financial years",
  "threshold": { "metric": "average_annual_turnover", "operator": ">=", "value": 50000000, "currency": "PKR" },
  "time_window": { "type": "financial_years", "count": 3, "years": ["2023-24", "2024-25", "2025-26"] },
  "conditions": ["Audited figures only"],
  "evidence_required": ["CA-certified balance sheets", "Form F-2"],
  "consequence": "Bid will be rejected",
  "sources": [
    { "file": "Main_RFP.pdf", "pdf_page": 25, "printed_page": 23, "clause": "3.2.1", "text": "The bidder shall have an average annual turnover of not less than ..." },
    { "file": "Main_RFP.pdf", "pdf_page": 9, "printed_page": 7, "clause": "Data Sheet 12", "text": "..." }
  ],
  "status": "active",
  "superseded_by": null,
  "confidence": 0.93,
  "flags": []
}
```

### 8.2 Example question (illustrative data shape)
```json
{
  "question_id": "Q-005",
  "finding_id": "F-0042",
  "priority": 5,
  "type": "numeric_series",
  "text": "What was the company's audited annual turnover in each of these financial years?",
  "fields": ["FY 2023-24", "FY 2024-25", "FY 2025-26"],
  "evaluation_rule": "average(fields) >= 50000000",
  "source_text": "The bidder shall have an average annual turnover of not less than ...",
  "source_ref": { "file": "Main_RFP.pdf", "printed_page": 23, "clause": "3.2.1" },
  "prefilled_from_profile": false,
  "validation_flags": []
}
```

---

## 9. Confidence Scoring

Each finding and question gets a confidence score (0–1) combining:

| Signal | Effect |
|---|---|
| Text source is OCR with low OCR confidence | Lower |
| Found in a clearly relevant section (e.g. "Eligibility Criteria") | Higher |
| Rules and LLM agree on category | Higher |
| Rules and LLM disagree | Lower + flag |
| Validation checks passed (numbers preserved, totals add up) | Higher |
| Conflicting values found elsewhere in the RFP | Lower + flag |
| Found in multiple places with the same values | Higher |

**Thresholds (initial, to be tuned):**
- ≥ 0.85 — normal
- 0.60 – 0.85 — shown with "please verify" marker
- < 0.60 — goes to coordinator's review queue before reaching the manager

---

## 10. Quality & Evaluation Plan

"Perfect" must be measurable. Without a test set, we cannot know whether a change helps or hurts.

### 10.1 Gold-standard dataset
- Collect **10–20 real Pakistan government RFPs** covering: digital vs scanned, federal vs provincial issuers, different sectors, with/without corrigenda.
- **Already available:**
  | File | Pages | Type | Use |
  |---|---|---|---|
  | SPHF-AI-BiddingDoc (Sindh, IFB PK-SPHF-21-NC-NCB) | 80 | Fully scanned | Test document #1 — existing 2-page summary acts as a partial answer key |
  | Bidding Documents FINAL | 81 | Fully scanned | Test document #2 |
  | **CDNS RFP P81748** — Back Office Operations & Workflow Automation (EPADS, federal) | 104 | **Digital**, 28 tables, no bookmarks | **Test document #3 and primary development sample** (see §18) |
  | CDNS RFP Understanding Document | 2 | Digital summary | **Answer key / target output** for the CDNS RFP |
- Gap: no RFP with a corrigendum yet; no provincial digital RFP yet.
- A person manually annotates every finding: category, thresholds, page references.
- Split: ~70% for development/tuning, ~30% held out for final testing only.

### 10.2 Metrics & targets
| Metric | What it measures | Target (v1) |
|---|---|---|
| **Mandatory criteria recall** | % of real mandatory criteria found | **≥ 98%** (most important) |
| Overall recall | % of all annotated findings found | ≥ 90% |
| Precision | % of findings that are real | ≥ 85% |
| Category accuracy | Correct category | ≥ 90% |
| Threshold accuracy | Numbers/units exactly right | ≥ 98% |
| Page reference accuracy | Correct page cited | ≥ 98% |
| Question faithfulness | Questions preserving all values & qualifiers | 100% of passed-validation questions |
| Weightage completeness | Extracted marks sum to stated total | 100% of RFPs, or flagged |
| Processing time | 250-page mixed RFP, end-to-end Part A | Target to be set after first benchmark |
| Manager time | Time to answer all questions | ≤ 15 minutes (with profile pre-fill) |

**Recall matters more than precision for mandatory criteria** — an extra question costs seconds; a missed criterion can cost the bid.

### 10.3 Regression testing
Every change to rules, prompts or models is re-run on the gold set; metrics are compared to the previous version before release.

---

## 11. Non-Functional Requirements

### 11.1 Performance
- Background processing with per-stage progress.
- OCR only where needed (Stage 2).
- Pages processed in parallel where possible.
- Caching by file hash; reprocessing only affected parts when a corrigendum is added.

### 11.2 Privacy & security
- RFPs and company answers are confidential.
- If a cloud LLM is used: data-processing agreement, no training on our data, minimum text sent (only relevant chunks, not the whole RFP).
- If a local LLM is used: no data leaves our infrastructure.
- Role-based access (coordinator / manager / viewer).
- Encrypted storage for uploaded files and profile data.

### 11.3 Auditability
- Every finding, question and answer traceable to source text.
- Full history of answer changes and reviewer actions.
- Versioning of rules, prompts and models used per RFP job, so results can be reproduced.

### 11.4 Configurability
- Keyword lists, regex patterns, taxonomy, currency/number formats, financial-year definition and confidence thresholds stored as configuration, not code.

### 11.5 Reliability
- A failed page or stage never silently drops content; failures are reported per page.
- LLM failures/timeouts → retry, then fall back to rule-only result with a flag.

---

## 12. Suggested Technology Stack

| Layer | Suggestion | Notes |
|---|---|---|
| Language | Python | Best ecosystem for PDF/OCR/NLP |
| PDF text, layout, tables | PyMuPDF | Fast, gives fonts and positions |
| OCR | RapidOCR | Lightweight, CPU-friendly |
| Scanned table structure | RapidTable (or equivalent) | Pairs with RapidOCR |
| NLP | spaCy | Sentences, entities, patterns |
| Text similarity (dedupe) | Fuzzy matching + sentence embeddings | For merging near-duplicates |
| LLM | Self-hosted Qwen 14B via Cloudflare, behind one pluggable interface | Decision D3, §2.1 |
| Backend API | FastAPI (or similar) | Upload, job status, questions, answers |
| Background jobs | Task queue (e.g. Celery / RQ / similar) | Long-running processing |
| Database | PostgreSQL (SQLite acceptable for prototype) | Findings, questions, answers, profile |
| File storage | Local disk / object storage | Original PDFs, uploaded proofs |
| Frontend | Web app for upload, review screen, report | Framework to be chosen |
| Reports | Excel (compliance matrix), PDF/HTML | |

---

## 13. Risks & Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Missed mandatory criterion | Bid disqualified | High-recall candidate detection, mandatory human review, recall metric on gold set |
| LLM drops or changes a threshold | Wrong eligibility verdict | Question validation (Stage 13), verbatim source shown next to every question |
| LLM invents a requirement | Wasted effort / wrong verdict | "Use only given text" rule, no-invention check, source link required |
| Poor OCR on low-quality scans | Wrong numbers | OCR confidence tracking, low-confidence numbers flagged |
| Tables broken across pages | Missing / mixed-up weightages | Cross-page table joining, weightage-sum validation |
| Corrigendum not applied | Outdated requirement used | File roles, amendment matching, superseded status, amendment log |
| Conflicting values in the RFP | Ambiguous requirement | Conflict detection; never auto-resolve, always flag |
| Manager answers carelessly | Wrong verdict | Value-type questions, proof upload, profile staleness checks, audit log |
| LLM endpoint exposed publicly via Cloudflare | Data leak / misuse | Cloudflare Access or API key on the endpoint; secrets in environment config only |
| 14B model too weak for some tasks | Low accuracy | Small focused inputs, schema-constrained output, rules first, validation, human review (§2.1) |
| Cloudflare timeout (524) / LLM server down | Stuck or failed jobs | Streaming, short requests, retries, rule-only fallback with flag, resumable jobs |
| Colab session expires / URL changes | LLM stages pause | Part A runs locally; checkpointed LLM results; resume on new URL; health check (§2.2) |
| Scanned documents are the norm | OCR errors in numbers, slow processing | OCR confidence tracking, number flags, parallel page processing, caching |
| Very new RFP format not covered by rules | Low recall | Configurable rules, LLM fallback, add each new RFP to gold set |

---

## 14. Phased Roadmap

### Phase 0 — Foundations
- Finalize taxonomy (§6) and open decisions (§17).
- Collect and annotate gold-standard RFPs.
- Define JSON output schema.

### Phase 1 — Extraction MVP (Part A)
**Progress (2026-11-26):**
- Phase 1 done: stages 1–9 incl. OCR (RapidOCR, cached, second reading of pages with a suspected missed line), EPADS profile, `BDS_TABLE` profile for "ITB x.y — value" data sheets (Sindh/PPRA/World Bank style), precedence (data sheet over standard ITB text), conflict detection.
- Phase 2 done: questions (stages 10–13, templates first), optional LLM rewording/ambiguity check with validation, evaluation and verdict (stage 16).
- Phase 3 largely done: company profile with pre-fill and expiry rules (stages 14, 17), FastAPI app + web page, answer history (audit trail).
- Verified on CDNS (digital EPADS) and SPHF (scanned Sindh) against the human summaries; 71 automated tests; browser-tested upload → answers → verdict → profile → pre-fill.
- Not yet: corrigendum/amendment handling (no sample yet), multi-file packages, login/roles, Excel export, more templates (KPPRA, PPRA Punjab), candidate classification by LLM.


- Stages 1–9 for digital PDFs first, then scanned/mixed.
- Output: findings JSON + simple report with page references.
- Measure recall/precision on gold set.

### Phase 2 — Questions & Answers (Parts B + C, basic)
- Stages 10–13: chunking, splitting, question generation, validation.
- Simple review screen; eligibility verdict; gap list.

### Phase 3 — Company Profile & Scoring
- Stages 14 and 17: profile pre-fill and saving.
- Estimated technical score with scoring slabs.
- Excel compliance matrix + full report.

### Phase 4 — Hardening
- Corrigenda/amendment handling refined.
- Assignments, audit trail, role-based access.
- Performance tuning, caching, regression test automation.

### Phase 5 — Extensions (future)
- Word/Excel input files.
- Additional languages.
- Bid / no-bid recommendation with reasoning.
- Analytics across past RFPs (common gaps, win/loss patterns).

---

## 15. Glossary

| Term | Meaning |
|---|---|
| **RFP** | Request for Proposal — document inviting bids |
| **Corrigendum / Addendum** | Official amendment to an issued RFP |
| **EMD / Bid security** | Deposit/guarantee submitted with a bid |
| **QCBS** | Quality and Cost Based Selection (technical + financial weighted) |
| **L1** | Lowest-price bidder wins (among qualified) |
| **Knock-out criterion** | Mandatory requirement; failing it means disqualification |
| **Finding** | One structured piece of extracted RFP information |
| **Atomic requirement** | A single, indivisible requirement (one question) |
| **Gold set** | Manually annotated RFPs used to measure accuracy |

---

## 16. Assumptions

- RFPs are Pakistan government tenders, primarily in English.
- RFPs are provided as PDFs, often fully scanned.
- Amounts are in PKR; financial year runs 1 July – 30 June unless the RFP says otherwise.
- A person (coordinator) is available to review flagged findings.
- The company can provide structured data (financials, certifications, project list) to seed the profile.
- Bid submission date is known (needed to resolve "last N financial years").

---

## 17. Open Questions

**Answered:**
| # | Question | Answer |
|---|---|---|
| Q1 | Cloud LLM or local/self-hosted LLM? | Self-hosted Qwen 14B via Cloudflare (§2.1) |
| Q2 | Which RFP types are the primary target? | Pakistan government tenders |
| Q3 | Currency / financial year? | PKR; FY 1 July – 30 June |
| Q1a | Reuse the Resume Analyzer's Colab notebook, or a copy? | Own copy with an API-key gate, sharing the Drive model cache (`colab/`) |

**Still open:**
| # | Question | Why it matters |
|---|---|---|
| Q2a | Mostly IT/software tenders (like CDNS, SPHF) or also works/goods/consultancy? | Shapes keyword lists and taxonomy extensions |
| Q4 | Do tenders include Urdu sections that must be extracted? | OCR models and NLP per language |
| Q4a | Can we obtain more RFPs — especially one with a corrigendum and some provincial (SPPRA / PPRA Punjab / KPPRA) digital ones? | Gold set coverage (§10.1) — full CDNS RFP now available |
| Q5 | Who are the users, and how many? Single company or multiple companies (multi-tenant)? | Access control, profile design |
| Q6 | Preferred report format for management (Excel, PDF, web)? | Output design (Stage 16) |
| Q7 | Is there existing company data (ERP, HR, document repository) to seed the profile? | Faster profile setup, fewer manual questions |
| Q8 | Expected volume (RFPs per month) and acceptable processing time? | Infrastructure sizing |
| Q9 | Should the system ever give a bid/no-bid *recommendation*, or only facts and verdicts? | Scope of Phase 5 |

---

## 18. Learnings from a Real Sample — CDNS RFP P81748

Source: *CDNS RFP – Provision & Implementation of Back Office Operations & Workflow Automation System* (EPADS, federal, Single Stage Two Envelope, QCBS, 17 Sep 2026). Compared against the 2-page CDNS "At a Glance" summary.

### 18.1 Document facts
- 104 PDF pages; every page has a text layer (digital); **no PDF bookmarks**; 28 tables.
- Every page has the EPADS footer *"e-Pak Acquisition and Disposal System (EPADS) generated document | © 2026 — Page X of 101"*.
- **Printed page ≠ PDF page:** PDF page 4 = printed "Page 1 of 101" (offset 3). The table of contents uses printed page numbers. This confirms both numbers must be stored.
- The table of contents is a plain-text page (title / number on alternating lines) and must be parsed to get the section structure.

### 18.2 EPADS standard skeleton (and where the value is)
| Section (printed page) | Content | Relevance |
|---|---|---|
| Procurement Notice (1) | Method, QCBS, deadline, EPADS link, bid security mention | High — dates, method |
| Instructions to Bidders (3–23) | **Standard boilerplate** (same across EPADS tenders) | Low/medium — generic rules; a few hard rules (original bid security before deadline) |
| Bid Data Sheet (24–29) | "BDS Clause Number N" — JV allowed?, documents required, currency, validity, deadline, opening, selection method, performance guarantee | **Very high** |
| Eligibility Criteria (30–31) | Allowed bidder types + registrations; numbered knock-out criteria with "Yes" (document required) | **Very high** |
| Evaluation Criteria (32–36) | QCBS weightage, technical marks, passing marks, scored criteria with slabs | **Very high** |
| Required Services (37–38) | Lots, positions, **bid security amount**, delivery schedule | High |
| Services Specifications / Scope of Work (40–42) | Pointers to Annexures | Cross-references |
| Price Schedule (43) | Empty price table template | Low |
| GCC / SCC (45–60) | Contract conditions | Medium — penalties, payment |
| Forms (61–70) | Bid securing declaration, contract, integrity pact, PG form | Documents checklist |
| Annexures 1–8 (71–92) | Detailed scope, SLA, financial proposal format, general terms | **High** — many hard requirements live here |
| Procurement / Additional Forms (76–101) | Experience, litigation, current contracts, net worth, turnover forms | Documents checklist + question templates |

### 18.3 Real-world problems this sample exposes
| # | Problem | Where | Design response |
|---|---|---|---|
| 1 | **Bid security stated four ways:** "Bid Security Not Applicable or Bid Securing Declaration" (Notice, p.1) · "Bid Security: 1800000 PKR" (Required Services, p.37) · "1% of the bid value… Bank Draft/Pay Order/CDR" (Annex-8 §8.1, p.92) · "Bid security in original" (Eligibility #7, p.31). The summary picked PKR 1.8 M | p.1, 31, 37, 92 | Conflict detection (Stage 9) — show **all** versions to the reviewer; never silently pick one |
| 2 | **Ambiguous criterion:** Eligibility #4 says "evidence of similar implementation… **for at least three (3) years**… running successfully for at least 6 months". The summary read it as "3 similar systems" — the text actually says 3 years | p.31 | LLM must flag ambiguity instead of guessing; question shows verbatim text; reviewer resolves |
| 3 | **Same requirement is both knock-out and scored:** min 16 AI staff (eligibility) + 16→48 staff slabs worth 15 marks (evaluation); PKR 150 M turnover (eligibility) + 150→300 M slabs worth 10 marks | p.31 & 32–34 | Link eligibility and evaluation findings; **one question answers both** (enter staff count once → pass/fail + marks) |
| 4 | **Turnover type matters:** "**cumulative AI-related** turnover of PKR 150 million over the last three years" — not average, not total company turnover | p.31 | Normalization stores aggregation type (cumulative / average / each year) and qualifiers ("AI-related") |
| 5 | **Hard requirements hidden in Annexures:** 99.5% uptime, LD 0.1%/day up to 10%, as-is report within 4 weeks, completion within 9 months, PBG 5% renewed yearly, contract signing within 10 days on Rs. 1000 stamp paper | Annex-6, Annex-8 (p.90–93) | Annexures are always processed in full, not skipped as "attachments" |
| 6 | **Scored items without slabs:** POC/MVP demos (NLU English+Urdu, text+voice, computer vision) and training plan, 5 marks each, "(Quantitative)" — committee judgment | p.35–36 | Question type "readiness" (Ready / Partly ready / Not ready) + estimated score range 0–max |
| 7 | **Text-quality issues:** one-word-per-line justified text; glued words ("AIrelated", "indicatingthat") | Throughout | Cleaning stage (Stage 4) |
| 8 | **Two submission channels:** bid online on EPADS only, but original bid security delivered physically before the deadline; financial proposal in a password-protected file | p.28, 74 | `BID_RULES` category; each becomes a checklist item |
| 9 | **Weightage validation works:** technical criteria 5+5+10+15+5+5+5+5+5 = **60** = stated Technical Marks; passing 36; QCBS 60/40 | p.32–36 | Confirms the sum-check in Stage 8 |
| 10 | **Two-part financial evaluation:** Cost A (5 modules) + Cost B (9 roles × 100 man-days, assumed, for evaluation only) | Annex-7 (p.73–75) | `EVAL_FIN` captures price structure for the bid team |

### 18.4 Worked example — CDNS eligibility → questions
| Finding (source) | Type | Generated question | Answer type | Auto-check |
|---|---|---|---|---|
| Legal presence in Pakistan IT industry ≥ 3 years; SECP or FBR registration (Elig. #1, p.30) | Mandatory + scored (5 marks: +1 per year beyond 3, max 5) | "On what date was the company registered (SECP / FBR)? Has it operated in the IT industry since then?" | Date + yes/no + upload | Years ≥ 3 → Met; marks = min(years − 3, 5) |
| Registered for income tax **and** sales tax, on ATL for both (Elig. #2, p.30) | Mandatory | "Is the company on the FBR Active Taxpayer List for income tax? For sales tax?" | Yes/No × 2 + upload | Both Yes → Met |
| Cumulative **AI-related** turnover ≥ PKR 150 M over last 3 years; declaration on letterhead (Elig. #3, p.31) | Mandatory + scored (10 marks: 150–199 M = 4 … ≥ 300 M = 10) | "What was the company's AI-related turnover in each of the last three financial years (PKR)?" | Numeric series | Sum ≥ 150 M → Met; slab → marks |
| Similar AI workflow-automation implementations, running ≥ 6 months (Elig. #4, p.31) — **ambiguous: 3 years or 3 systems?** | Mandatory + scored (5 marks: 1 per system, max 5) | "How many AI-powered workflow automation systems has the company implemented in the last 3 years that have been running successfully for at least 6 months?" + ⚠ ambiguity note | Count + list + upload | Flagged for reviewer to confirm the rule |
| ≥ 16 full-time staff, BS CS or related, ≥ 2 years AI project experience (Elig. #5, p.31) | Mandatory + scored (15 marks: 16–19 = 3 … ≥ 48 = 15) | "How many full-time staff hold a BS in Computer Science (or related) **and** have at least 2 years of AI project experience?" | Count + upload (payroll / CVs) | ≥ 16 → Met; slab → marks |
| Affidavit on Rs.100+ stamp paper: not blacklisted, not in litigation (Elig. #6, p.31) | Mandatory | "Is the company free of any blacklisting and pending litigation, so the affidavit can be signed?" | Yes/No | Yes → Met; adds affidavit to document checklist |
| Bid security in original (Elig. #7, p.31) — **amount in conflict** (§18.3 #1) | Mandatory | "Can the company arrange the bid security (amount to be confirmed: PKR 1.8 M or 1% of bid value) as a pay order / bank draft / CDR and deliver the original to CDNS Islamabad before 6 Oct 2026, 11:00 AM?" | Yes/No | ⚠ conflict flag shown |
| JV/consortium not allowed (BDS 3, p.25) | Mandatory (bid rule) | "Will the company bid alone (no JV or consortium partner)?" | Yes/No | Yes → Met |

Result on this sample: 7 knock-out questions + 5 scoring-only questions (client references, 3 demos, training plan) — about **12–15 questions** for the manager instead of 104 pages.

---

## Appendix A — Starting Vocabulary for Pakistan Government Tenders

Stored as configuration (Stage 6); grows with every new sample.

**Section / heading names**
Procurement Notice · Invitation for Bids (IFB) · Instructions to Bidders (ITB) · Bid Data Sheet (BDS) · Eligibility Criteria · Qualification Criteria · Evaluation Criteria · Technical Evaluation Criteria · Schedule of Requirements · Required Services · Technical Specifications · Terms of Reference (TOR) · Scope of Work · Price Schedule · Bill of Quantities (BOQ) · General Conditions of Contract (GCC) · Special Conditions of Contract (SCC) · Bid Securing Declaration · Integrity Pact · Performance Guarantee Form · Annex / Annexure · Procurement Forms · Corrigendum · Addendum · Pre-bid meeting minutes

**Procurement rules & methods**
Public Procurement Rules 2004 (PPRA, federal) · Sindh Public Procurement Rules 2010 (SPPRA) · Punjab Procurement Rules 2014 (PPRA Punjab) · KPPRA Rules · EPADS / e-Pak Acquisition and Disposal System · Single Stage One Envelope · Single Stage Two Envelope · Two Stage · Open Competitive Bidding · QCBS · Least Cost · Most Advantageous Bid · Passing marks · Grievance Redressal Committee (GRC)

**Registrations & legal**
SECP · NTN · FBR · STRN / GSTN · Active Taxpayer List (ATL) · income tax · sales tax · SRB / PRA / KPRA / BRA (provincial sales tax on services) · PSEB · PEC · NADRA / CNIC / NICOP · Chamber of Commerce · sole proprietorship · partnership · private limited · public limited · blacklisted · debarred · litigation · affidavit · stamp paper · power of attorney · undertaking · declaration on letterhead

**Securities & commercial**
Bid security · Earnest money · Bid Securing Declaration · Call Deposit (CDR) · Pay Order · Bank Draft · Demand Draft · Bank Guarantee · Performance Guarantee / Performance Bank Guarantee (PBG) · scheduled bank · bid validity · liquidated damages · penalty · per day · up to … % of contract value · withholding tax · GST / SST

**Requirement language**
shall · must · should · is required · mandatory · at least · minimum · not less than · no less than · or above · over the last · in the last … years · similar nature · similar assignments · successfully completed · running successfully · completion certificate · work order · experience letter · full-time staff · degree in

**Rejection / disqualification language**
shall be rejected · rejected straight away · disqualified straightaway · non-responsive · shall not be entertained · shall not be considered · will not be permitted · forfeited

**Scoring markers**
Weightage · Technical Marks · Passing Marks · Max marks · (Qualitative) · (Quantitative) · (Doc Required) · slab lines ending in "(N)" · "Total"

**Amount / date patterns (examples)**
"PKR 150 million" · "1800000 PKR" · "Rs. 1,800,000/-" · "Rs.100 stamp paper" · "18 Lac" · "1.5 Crore" · "5.00%" · "Tuesday, October 6, 2026 11:00 AM" · "FY 2026-27" · "180 Days" · "twenty-eight (28) days"
