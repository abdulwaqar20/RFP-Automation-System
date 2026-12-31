# RFP Automation System

Takes a tender (RFP) PDF, checks whether your company is eligible to bid, and drafts the technical proposal as a Word file.

| Stage | Folder | What it does |
|---|---|---|
| 1. Evaluation | `RFP-Evaluation/` | Extracts criteria, marks, dates, securities and documents with page references. Asks you questions and returns an eligibility verdict and estimated technical score. |
| 2. Technical Solution Generator | `rfp_sys/` | Extracts requirements, inserts approved company text, writes the gaps with an LLM and builds a `.docx`. |

`gateway.py` runs both as one app. Only an RFP with the verdict **eligible** can move from Stage 1 to Stage 2.

```
PDF ─► Stage 1: read/OCR ─► extract ─► questions ─► verdict
                                                      │ eligible
                                                      ▼
       Stage 2 (Technical Solution Generator): ingest ─► chunk ─► index ─► requirements ─► generate ─► assemble ─► proposal_draft.docx
```

Stage 1 is mainly built around Pakistani government tenders.

## Tech stack

- **Backend:** Python, FastAPI, SQLite, PyMuPDF, RapidOCR
- **Frontend:** React 18 + Vite (Stage 1), plain HTML/JS (Stage 2)
- **Retrieval:** BGE-M3 embeddings, Qdrant, BM25, reciprocal rank fusion
- **LLM:** Qwen3 on vLLM or Ollama (Stage 2), optional Qwen for question checks (Stage 1)
- **Hosting for models:** Modal, your own GPU server (vLLM), Google Colab or local Ollama

## Requirements

- Python **3.10–3.12**. The OCR package doesn't install on 3.13+.
- Node.js 18+
- For Stage 2: an LLM server. Embeddings run locally or remotely.
- Optional: LibreOffice, to fill page numbers into the proposal's table of contents

## Setup

Commands assume the repository root.

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate

pip install -r RFP-Evaluation/requirements.txt -r rfp_sys/requirements.txt
pip install openai httpx python-dotenv   # used by the code, not in the requirements files

cd RFP-Evaluation/frontend
npm ci
npm run build
cd ../..

cp rfp_sys/.env.example rfp_sys/.env
cp RFP-Evaluation/.env.example RFP-Evaluation/.env   # optional AI check
```

Edit the `.env` files (see [Configuration](#configuration)), then:

```bash
python gateway.py
```

Open <http://127.0.0.1:8000>.

| URL | Page |
|---|---|
| `/stage1/` | Upload and evaluate RFPs |
| `/stage2/` | Proposal generation |
| `/stage1/docs`, `/stage2/docs` | API docs |

## Using the app

1. Upload a tender PDF (150 MB max). Keep OCR on for scanned files. The first OCR run takes about 8–10 s per page; results are cached.
2. Answer the questions. The verdict and score update as you go.
3. Review **Findings**, including conflicts that need a human decision.
4. If eligible, hand the RFP over to Stage 2 and generate the proposal.
5. Download the draft. Resolve every `[VENDOR TO CONFIRM: ...]` and read the validation report before using it.

## How Stage 1 decides

### Questions

Questions are built from the tender text, not hard-coded. They are numbered `Q-01`, `Q-02`, … in the order the page shows them: Eligibility, Bid rules, Scored items, Documents. If a tender has lots, each question starts with `Lot-I:`, `Lot-II:` and so on. The optional AI check only rewords questions and flags unclear ones. It never changes marks.

### Verdict

- The verdict comes only from the **mandatory** questions. The score never decides it.
- Any mandatory question answered No gives **not eligible**. Any left blank or unclear gives **needs review**. All Yes gives **eligible**.
- If the tender has **lots**, one eligible lot is enough. The page shows a verdict per lot.
- If no eligibility criteria could be read from the PDF, the verdict is **needs review**.
- Some questions (for example a minimum number of years) need a reviewer to set the limit first. Until then they stay as **needs review**.

### Technical score

- Shown on the Tenders list and the tender page, per lot, as `min–max / total` and the passing marks.
- Questions with exact slabs (years of experience, number of projects) give exact marks.
- Items judged by a committee (for example approach or presentation) can't be known in advance. They give a rough range from your answer: ready 60–100% of the marks, partly ready 20–60%, not ready 0. These percentages are fixed in code.
- A tender awarded on price alone, with no technical marks (for example SPHF), shows `—`.
- Marks come from the tender's own table. Nothing is estimated beyond the ranges above.

### Readers

`rfp_pipeline` tries these in turn: EPADS standard bidding document, Bid Data Sheet table, criteria tables, forms, then two generic readers for other layouts.

- `marks_table.py` reads "S# | Evaluation Criteria | Weightage" tables with `NN Marks`. It runs only when no technical evaluation was found by the other readers.
- `lot_eligibility.py` reads numbered eligibility items per lot and the bid security table.

Known limits: the marks reader only understands the "Weightage / NN Marks" layout. For EPADS tenders the Bid Data Sheet isn't fully read, so some values (such as bid security) can be missing and a few questions stay vague.

### Handoff to Stage 2

Stage 1 stores only the Stage 2 `job_id` for each tender. A repeat click reuses the same job. Stage 2 keeps the generated text.

## Configuration

### `rfp_sys/.env`

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BACKEND` | `ollama` | `ollama` or `vllm` |
| `BASE_URL` | `http://localhost:11434` | LLM server URL, without `/v1` |
| `LLM_API_KEY` | empty | Sent as a Bearer token |
| `LLM_MODEL` | `qwen3:14b` | Must match the served model name |
| `LLM_THINK` | `false` | Qwen3 thinking mode |
| `LLM_TEMPERATURE` | `0.1` | |
| `LLM_NUM_CTX` | `8192` | Ollama context size |
| `LLM_WORKERS` | `1` | Parallel calls (vLLM only). Use `6` on Modal. |
| `LLM_TIMEOUT_S` | `300` | Seconds before a call times out. Use `600` on Modal. |
| `LLM_CACHE` | `true` | Reuse saved LLM answers |
| `EMBED_BASE_URL` | empty | Remote embedding server. Empty runs the model locally. |
| `EMBED_PATH` | `/v1/embeddings` | |
| `EMBED_API_KEY` | `LLM_API_KEY` | |
| `EMBED_MODEL` | `BAAI/bge-m3` | 1024 dimensions expected |
| `EMBED_DEVICE` | `cpu` | `cuda` for a local GPU |
| `EMBED_BATCH` | `16` | `32` is faster on Modal |
| `APP_USER`, `APP_PASSWORD` | empty | Login for the Stage 2 app. Set both to turn it on. |
| `QDRANT_URL` | empty | Empty uses embedded Qdrant |
| `JOBS_DIR` | `rfp_sys/data/jobs` | |
| `KB_DIR` | `rfp_sys/data/knowledge_base` | |

Suggested for Modal: `LLM_TIMEOUT_S=600`, `LLM_WORKERS=6`, `GEN_WORKERS=3`, `EMBED_BATCH=32`. Too many parallel calls queue on the GPU, time out and leave `[VENDOR TO CONFIRM: SCS to write the response for REQ-...]` in the text.

Tuning options:

- Routing: `SEM_MIN`, `SEM_GAP`, `SEM_TOP_N`, `SEM_EXAMPLES`, `SEM_EXAMPLE_POOL`, `SEM_VERIFY_SECTIONS`, `SEM_CENTROID_WEIGHT`
- Writing: `GEN_WORKERS`, `GEN_PARALLEL`, `GEN_BATCH_MAX`, `GEN_BATCH_CHARS`, `GEN_MAX_TOKENS`, `GEN_PREVIEW`, `REPEAT_MAX`, `SKIP_EMPTY_SECTIONS`

### `RFP-Evaluation/.env` (optional)

| Variable | Default |
|---|---|
| `LLM_BASE_URL` | empty (AI check off). Includes `/v1`. |
| `LLM_API_KEY` | empty |
| `LLM_MODEL` | `qwen2.5:14b` |
| `LLM_STREAM` | `true` |
| `LLM_TIMEOUT` | `120` |
| `LLM_REASONING_EFFORT` | `none` |

`RFP_DATA_DIR` and `RFP_CACHE_DIR` move Stage 1's data and OCR cache. Set them in the shell, not in `.env`.

**Gateway conflict:** `rfp_sys/.env` is loaded into the process environment, which overrides `RFP-Evaluation/.env`. So under `gateway.py`, Stage 1 uses Stage 2's `LLM_API_KEY` and `LLM_MODEL`. The AI check works only if both stages share them; otherwise it's skipped or fails, and the app carries on without it.

## Model servers

### Modal (Stage 2)

```bash
pip install modal
modal setup
modal deploy modal_llm.py           # Qwen3-14B, L40S
modal deploy modal_embeddings.py    # BGE-M3, L4
```

Both endpoints require a Modal proxy token. In `rfp_sys/.env`:

```ini
LLM_BACKEND=vllm
BASE_URL=https://<your-llm-endpoint>.modal.run
EMBED_BASE_URL=https://<your-embedding-endpoint>.modal.run
LLM_MODEL=qwen3-14b
LLM_API_KEY=wk-xxxx.ws-xxxx
```

Modal bills GPU time. `min_containers=1` keeps a GPU on and **bills all day**; with `0` the first call after idle waits about 1 minute for the model to load. Stopping the app on your machine does not stop Modal: run `modal app stop rfp-qwen3` and `modal app stop rfp-embeddings` when done.

Settings used in `modal_llm.py`: `max_containers=1`, `scaledown_window=120`, `@modal.concurrent(max_inputs=16)` and the vLLM flags `--max-num-seqs 16 --quantization fp8 --enable-prefix-caching --gpu-memory-utilization 0.92`.

`warmup.py` loads both models. It reads a hard-coded `D:\...` path for `.env`, so change that first. `rfp_sys/test.py` checks both endpoints:

```bash
cd rfp_sys && python test.py
```

### Your own GPU server (20 GB)

Run the LLM on the server with vLLM and keep embeddings on Modal:

```bash
vllm serve Qwen/Qwen3-14B --served-model-name qwen3-14b --quantization fp8 --kv-cache-dtype fp8 \
  --max-num-seqs 6 --max-model-len 8192 --host 127.0.0.1 --port 8000 --api-key "$LLM_API_KEY"
```

Use two `.env` files. Laptop: the Modal URLs. Server: `LLM_BACKEND=vllm`, `BASE_URL=http://127.0.0.1:8000`, `LLM_API_KEY`, and `EMBED_BASE_URL` / `EMBED_API_KEY` for Modal.

### Colab (Stage 1)

Run `RFP-Evaluation/colab/RFP_Model_Worker.ipynb` on a T4 GPU and copy the printed values into `RFP-Evaluation/.env`. See [colab/README.md](RFP-Evaluation/colab/README.md).

### Ollama (local)

Point `BASE_URL` (Stage 2) or `LLM_BASE_URL` (Stage 1, with `/v1`) at `http://127.0.0.1:11434`.

## Command line

### Stage 1

```bash
cd RFP-Evaluation
python -m rfp_pipeline "path/to/rfp.pdf" [--out output] [--no-ocr]
```

Writes `<name>.json` and `<name>.report.md`.

### Stage 2

```bash
cd rfp_sys
python cli.py check                     # LLM, embeddings, Qdrant, BM25, parser
python cli.py kb --preview              # build and verify the knowledge base map
python cli.py init path/to/rfp.pdf      # prints the job id
python cli.py run <job> ingest
python cli.py run <job> chunk
python cli.py run <job> index
python cli.py run <job> requirements
python cli.py run <job> generate
python cli.py run <job> assemble
python cli.py status <job>
python cli.py jobs
python cli.py search <job> "bid security"
```

| `run` option | Effect |
|---|---|
| `--force` | Rerun a finished stage |
| `--dry-run` | Show the plan only (requirements, generate) |
| `--limit N` | Trial run |
| `--include-all` | Also read ITB/GCC/SCC/forms |
| `--section 4.2` | Generate selected sections (repeatable) |
| `--redo` | Rewrite even if inputs are unchanged |
| `--replan` | Rebuild `mapping.json` |
| `--apply-semantic` | Apply semantic placement |

Stage 2 can also run alone with `python main.py` from `rfp_sys/`.

## API

Prefix with `/stage1` or `/stage2` under the gateway.

**Stage 1**

| Method | Path |
|---|---|
| POST, GET | `/api/rfps` |
| GET, DELETE | `/api/rfps/{id}` |
| POST | `/api/rfps/{id}/retry` |
| GET | `/api/rfps/{id}/{result,report,pdf,questions}` |
| PUT | `/api/rfps/{id}/answers/{qid}`, `/api/rfps/{id}/decisions/{qid}` |
| GET | `/api/rfps/{id}/answers/{qid}/history` |
| POST | `/api/rfps/{id}/profile` |
| GET | `/api/profile` |
| DELETE | `/api/profile/{key}` |
| POST | `/api/tenders/{id}/handoff` |
| GET | `/api/tenders/{id}/stage2` |

The tender list and detail responses include `score` (per lot: `min`, `max`, `total`, `passing`, `lots`) and, for tenders with lots, `lot_verdicts`.

**Stage 2**

| Method | Path | Notes |
|---|---|---|
| POST, GET | `/jobs` | Upload is refused under the gateway |
| GET | `/jobs/{id}` | Status |
| POST | `/jobs/{id}/pipeline`, `/jobs/{id}/run/{stage}` | One run at a time |
| GET | `/jobs/{id}/{log,requirements,ledger,validation,search}` | |
| GET, PUT | `/jobs/{id}/mapping` | |
| GET | `/jobs/{id}/{view,live,preview,proposal,outline}` | Live view |
| GET | `/jobs/{id}/download/{name}` | e.g. `proposal_draft.docx` |
| GET, PUT | `/kb/rules` | |
| GET | `/kb`, `/kb/paragraph-map` | |
| POST | `/kb/preview` | |
| GET | `/health`, `/llm` | |

## Proposal and knowledge base

The structure is defined in `rfp_sys/resources/proposal_structure.json`:

1. Understanding of Requirements
2. Proposed Design Samples (filled manually)
3. Project Management Approach & Methodology
4. Software Development Approach and Methodology
5. Proposed Security and Compliances

Approved text lives as `.docx` files in `data/knowledge_base/` and is copied word for word. `kb_rules.yaml` controls where each part goes, whether it depends on the RFP, and whether it needs confirmation. `{client_name}` and `{project_name}` are filled in the copy.

Each requirement is checked against the approved text. The LLM writes only what is partly or not covered, and `ledger.csv` records the coverage.

### Tuning sections in `proposal_structure.json`

- `vendor_short` and `vendor_alt` ("SCS" and "Sapphire"): the vendor is named once or twice per subsection, not in every sentence.
- `routing` and `module_skip`: send each requirement to a subsection, or to `commercial`. `module_skip` keeps general conditions and bid forms out of 1.4.
- **1.4:** `module_names`, `block_headings` (headings that must never appear), `max_paragraphs_per_module` with `reqs_per_paragraph` and `max_paragraphs_hard` (a bigger module may have more paragraphs, up to the hard limit), `strip_marketing` and `strip_result_clauses`. The section opens with one lead-in sentence and each module starts with its own name.
- **3.6:** `quote_requirements` copies milestones and service levels from the RFP; `per_phase` writes each phase separately.
- Keep these rules general. Do not put one RFP's names or numbers in them.

A finished section is rewritten only when its inputs change or you press **Redo** (`--redo`). Changing `.env` does not rewrite it. Start a new job to regenerate everything.

## Deploying

- Serve over HTTPS. The login is basic auth and sends the password in clear text without it.
- Stage 2 has a login (`APP_USER`, `APP_PASSWORD`). Stage 1 has none: protect `/stage1` at the reverse proxy (for example nginx `auth_basic`) or do not expose it.
- Bind the app to `127.0.0.1`, let only the proxy reach it, and open only ports 80 and 443.
- Run as a non-root user.
- Keep keys in `.env`, never in code or chat. If a key was pasted anywhere, create a new one in Modal and revoke the old one. Do not share a zip that contains a real `.env`.
- The app needs only HTTPS access to the Modal URLs, or to the local vLLM.

## Project structure

```
├── gateway.py               # Both stages in one app
├── modal_llm.py             # Qwen3-14B on Modal
├── modal_embeddings.py      # BGE-M3 on Modal
├── warmup.py                # Loads the Modal models
├── RFP-Evaluation/
│   ├── app/                 # API, job queue, SQLite store
│   ├── rfp_pipeline/        # PDF/OCR, extraction, questions, scoring
│   │   ├── profiles/        # EPADS and Bid Data Sheet readers
│   │   ├── marks_table.py   # "Weightage / NN Marks" tables
│   │   ├── lot_eligibility.py  # Per-lot eligibility items and bid security
│   │   ├── questions.py     # Builds and numbers the questions
│   │   └── evaluate.py      # Verdict and score
│   ├── frontend/            # React app
│   ├── colab/               # Model worker with API-key proxy
│   ├── tests/
│   └── plan.md              # Design document
└── rfp_sys/
    ├── rfp_sys/
    │   ├── api/             # API and web page
    │   ├── core/            # Jobs, manifest, LLM client, health
    │   ├── pipeline/        # Ingest, chunk, index, retrieve, extract
    │   └── proposal/        # Knowledge base, writing, validation, DOCX
    ├── data/knowledge_base/
    ├── resources/
    ├── tools/scan_project.py
    └── cli.py, main.py
```

## Data

| Path | Contents |
|---|---|
| `RFP-Evaluation/data/` | SQLite database, uploaded PDFs, results |
| `RFP-Evaluation/.cache/` | OCR cache |
| `rfp_sys/data/jobs/<job>/` | Parsed files, indexes, requirements, proposal, output, logs |
| `rfp_sys/data/.llm_cache/` | Saved LLM answers |

These are git-ignored. Question numbers and verdicts are saved when a tender is uploaded. After a code change, delete the tender and upload it again to see the new questions.

## Tests

```bash
cd RFP-Evaluation
python -m unittest discover -s tests -t .
python -m unittest colab/tests/test_auth_proxy.py
```

Some tests need real tender PDFs and are skipped without them:

| Variable | Tender |
|---|---|
| `RFP_CDNS_PDF` | CDNS |
| `RFP_SPHF_PDF` | SPHF |
| `RFP_SPHF_REVISED_PDF` | SPHF (revised) |
| `RFP_HEMIS_PDF` | HEMIS |
| `RFP_PSEB_PDF` | PSEB |

`RFP_SLOW_TESTS=1` enables slow ones. Stage 2 has no unit tests.

## Known issues

- **Use `python gateway.py` for the web UI.** The frontend is built for `/stage1/`, so `python -m app` on its own serves a blank page, and `npm run dev` can't reach its API.
- Under the gateway, Stage 2's LLM key and model override Stage 1's.
- `openai`, `httpx` and `python-dotenv` are missing from the requirements files. `RFP-Evaluation/requirements.txt` also lacks `fastapi`, `uvicorn` and `python-multipart`, so Stage 1 alone needs them installed too.
- `warmup.py` has a machine-specific `.env` path.
- Only Stage 2 has a login. Keep Stage 1 on `127.0.0.1` or protect it at the proxy.
- A context-length error (`maximum context length is 8192`) or `too long for one call, splitting` means a prompt was too big: lower `GEN_BATCH_MAX` or `GEN_BATCH_CHARS`.
- Scores for committee-judged items are rough ranges, not exact marks.
- The marks reader understands only the "Weightage / NN Marks" layout, and EPADS bid data sheets aren't fully read.
