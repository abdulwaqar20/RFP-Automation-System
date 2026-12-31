# Technical Solution Generator

Stage 2 of the RFP Automation System. It reads a tender (RFP) PDF, extracts the requirements, inserts approved company text and writes the missing parts of the technical proposal with an LLM. The result is a Word file (`proposal_draft.docx`) in which every requirement is traced to its RFP page.

It runs alone (`python main.py`) or inside the gateway at `/stage2`. See the root README for Stage 1 and the gateway.

## Pipeline

```
PDF ─► ingest ─► chunk ─► index ─► requirements ─► generate ─► assemble ─► validate
```

| Step | What it does |
|---|---|
| ingest | Reads the PDF into text with page numbers |
| chunk | Splits the text into chunks that keep their section path |
| index | Embeds the chunks (BGE-M3) and builds Qdrant and BM25 indexes |
| requirements | Extracts each requirement with id, priority, category and RFP page |
| generate | Places each requirement in a proposal subsection, checks what the approved text already covers, and writes only the gaps |
| assemble | Builds `output/proposal_draft.docx` |
| validate | Writes the validation report and the coverage ledger |

Each job has its own folder: `data/jobs/<job>/`.

## Setup

Python 3.10 to 3.12.

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # then edit .env
```

Optional: LibreOffice, to fill page numbers into the table of contents.

## Run

```bash
python main.py                    # web page and API on http://127.0.0.1:8000
```

Command line:

```bash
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
| `--force` | Rerun a finished step |
| `--dry-run` | Show the plan only (requirements, generate) |
| `--limit N` | Trial run |
| `--include-all` | Also read ITB, GCC, SCC and forms |
| `--section 4.2` | Generate only that subsection (repeatable) |
| `--redo` | Rewrite even if the inputs are unchanged |
| `--replan` | Rebuild `mapping.json` |
| `--apply-semantic` | Apply semantic placement |

## Models

- **LLM:** Qwen3-14B on vLLM (Modal, or your own GPU server). Ollama also works.
- **Embeddings:** BAAI/bge-m3, on Modal or on this machine.

Modal and server setup are in the root README.

## Settings (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BACKEND` | `ollama` | `ollama` or `vllm` |
| `BASE_URL` | `http://localhost:11434` | LLM server URL, without `/v1` |
| `LLM_API_KEY` | empty | Bearer token |
| `LLM_MODEL` | `qwen3:14b` | Must match the served model name |
| `LLM_THINK` | `false` | Qwen3 thinking mode |
| `LLM_TEMPERATURE` | `0.1` | |
| `LLM_NUM_CTX` | `8192` | Context size |
| `LLM_WORKERS` | `1` | Parallel calls (vLLM only). `6` on Modal. |
| `LLM_TIMEOUT_S` | `300` | Seconds before a call times out. `600` on Modal. |
| `LLM_CACHE` | `true` | Reuse saved LLM answers |
| `EMBED_BASE_URL` | empty | Remote embedding server. Empty runs the model on this machine. |
| `EMBED_API_KEY` | `LLM_API_KEY` | |
| `EMBED_MODEL` | `BAAI/bge-m3` | |
| `EMBED_DEVICE` | `cpu` | `cuda` for a local GPU |
| `EMBED_BATCH` | `16` | `32` on Modal |
| `QDRANT_URL` | empty | Empty uses embedded Qdrant |
| `JOBS_DIR`, `KB_DIR` | `data/jobs`, `data/knowledge_base` | |
| `APP_USER`, `APP_PASSWORD` | empty | Login for the web page. Set both to turn it on. |

Writing speed:

| Variable | Default | Purpose |
|---|---|---|
| `GEN_WORKERS` | `2` | LLM calls in flight while writing (`3` on Modal) |
| `GEN_PARALLEL` | `1` | Subsections written at the same time |
| `GEN_BATCH_MAX` | `6` | Requirements per call |
| `GEN_BATCH_CHARS` | `3500` | Characters of requirement text per call |
| `GEN_MAX_TOKENS` | `1200` | Tokens the model may write per call |
| `GEN_PREVIEW` | `true` | Live preview while writing |

Too many parallel calls queue on the GPU, time out and leave `[VENDOR TO CONFIRM: SCS to write the response for REQ-...]` in the text.

## Using the page

1. Upload a tender PDF and run the pipeline.
2. Read the requirements and the mapping. `mapping.json` can be edited.
3. Generate the proposal. Subsections appear in order while they are written.
4. Download the draft.
5. Resolve every red `[VENDOR TO CONFIRM]` and read the validation report.

A finished subsection is rewritten only when its inputs change or you press **Redo**. Changing `.env` does not rewrite it. Start a new job to regenerate everything.

## Approved text (knowledge base)

Approved company text lives as `.docx` files in `data/knowledge_base/` and is copied word for word. `kb_rules.yaml` controls where each part goes, whether it depends on the RFP, and whether it needs confirmation. `{client_name}` and `{project_name}` are filled in the copy. Each requirement is checked against this text. The LLM writes only what is partly or not covered.

## Proposal structure: `resources/proposal_structure.json`

1. Understanding of Requirements (1.1 to 1.5)
2. Proposed Design Samples (filled manually)
3. Project Management Approach & Methodology (3.1 to 3.6)
4. Software Development Approach and Methodology (4.1 to 4.15)
5. Proposed Security and Compliances (5.1 to 5.5)

Main keys:

- `vendor_short`, `vendor_alt`, `vendor_full`: how the vendor is named. It is named once or twice per subsection, alternating "SCS" and "Sapphire".
- `routing`: rules (path, keywords, category) that send a requirement to a subsection or to `commercial`.
- `module_skip`: keeps general conditions and bid forms out of 1.4.
- Per subsection: `instruction`, `rules`, `checks`, `require_grounding`, `move_out`, `dedupe`, `no_placeholders`.
- **1.4:** `module_names`, `block_headings`, `max_paragraphs_per_module`, `reqs_per_paragraph`, `max_paragraphs_hard`, `strip_marketing`, `strip_result_clauses`. The section opens with one lead-in sentence and each module starts with its own name.
- **3.6:** `quote_requirements` copies milestones and service levels from the RFP; `per_phase` writes each phase separately.

Keep these rules general. Do not put one RFP's names or numbers in them.

## Output

| Path | Contents |
|---|---|
| `output/proposal_draft.docx` | The draft |
| `proposal/<id>.json` | One file per subsection |
| `proposal/mapping.json` | Requirement to subsection |
| `proposal/ledger.csv` | Every requirement and where it is answered |
| `proposal/report.json` | Counts and flags |
| `validation/validation_report.md` | Problems and warnings |
| `validation/vendor_confirm.csv` | What the vendor must still supply |

## API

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

## Project structure

```
rfp_sys/
├── rfp_sys/
│   ├── api/          # API and web page
│   ├── core/         # Jobs, manifest, LLM client, health
│   ├── pipeline/     # Ingest, chunk, index, retrieve, extract
│   └── proposal/     # Knowledge base, writing, validation, DOCX
├── data/knowledge_base/
├── resources/        # proposal_structure.json
├── tools/scan_project.py
└── cli.py, main.py
```

## Troubleshooting

| Problem | Cause and fix |
|---|---|
| `too long for one call, splitting` or HTTP 400 "maximum context length" | The prompt plus the answer is over 8192 tokens. Lower `GEN_BATCH_MAX` or `GEN_BATCH_CHARS`. |
| `[VENDOR TO CONFIRM: SCS to write the response for REQ-...]` | A call timed out or returned bad JSON. Set `LLM_TIMEOUT_S=600`, `GEN_WORKERS=3`, `LLM_WORKERS=6`, then Redo that subsection. |
| Same text after changing `.env` | The subsection is cached. Press Redo, or start a new job. |
| Slow first call | Modal cold start, about 1 minute. |
| Client name shows `[VENDOR TO CONFIRM]` | Delete `proposal/client_name.json` in the job folder and run again, or set `client_short` in `job_meta.json`. |

## Security

- Set `APP_USER` and `APP_PASSWORD`, and serve over HTTPS (basic auth sends the password in clear text without it).
- Bind to `127.0.0.1` and let only a reverse proxy reach the app.
- Keep keys in `.env`. If a key was ever pasted anywhere, create a new one and revoke the old one.