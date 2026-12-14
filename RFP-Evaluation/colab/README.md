# Colab model worker (with API key)

The pipeline runs on your PC. Colab only runs the AI model (`qwen2.5:14b` on Ollama, free T4 GPU) and gives it a
public Cloudflare link. Unlike the Resume Analyzer's worker, **this link is protected by an API key**: requests
without the right key are refused before they reach the model.

```
Pipeline on your PC ──HTTPS──► Cloudflare link ──► API-key gate (auth_proxy.py) ──► Ollama (qwen2.5:14b)
   sends the key                 (*.trycloudflare.com)   refuses wrong / missing key    only reachable inside Colab
```

## What is on your Google Drive

| Folder | Contents | Shared? |
|---|---|---|
| `MyDrive/resume_model_worker/` | Model cache (~9 GB) + `cloudflared` | Shared with the Resume Analyzer — **not downloaded again** |
| `MyDrive/rfp_model_worker/` | `api_key.txt` — this worker's key | RFP worker only |

## First time

1. Upload `RFP_Model_Worker.ipynb` to Colab (colab.research.google.com > Upload notebook), signed in with the
   Google account that holds the model cache. After that it is in your Drive under *Colab Notebooks*.
2. **Runtime > Change runtime type > T4 GPU**.
3. **Runtime > Run all**, allow Drive access.
4. When it prints `RFP WORKER READY`, copy the lines into the pipeline's `.env` (see `.env.example` in the
   project root):

       LLM_BASE_URL=https://xxxx.trycloudflare.com/v1
       LLM_API_KEY=...            (shown only the first time)
       LLM_MODEL=qwen2.5:14b

## Every time after that

Run all again. **Only `LLM_BASE_URL` changes** (the link is new every session); the key stays the same.

## Changing the key

If the key may have leaked: set `NEW_KEY = True` in the Settings cell, Run all, copy the new `LLM_API_KEY`,
then set `NEW_KEY` back to `False`. The old key stops working immediately.

## What the notebook checks before printing READY

- A GPU is attached.
- The gate refuses a request with **no** key (401) and with a **wrong** key (401), and accepts the right key (200).
- The Cloudflare link answers (`/health`); if not yet, it prints a warning — wait a minute.

Every 10 minutes it prints whether Ollama, the gate and the link are still running.

## Limits (free Colab)

- The session ends after ~90 minutes idle or 12 hours at most; keep the tab open while the pipeline works.
- One GPU session at a time on a free account: run **either** this worker **or** the Resume Analyzer's worker.
  The Resume Analyzer can also use this worker: set its `OLLAMA_COLAB_URL` to the link and `OLLAMA_API_KEY`
  to the key.
- 2 requests are answered at the same time (`PARALLEL`).

## Security notes

- Ollama listens only on `127.0.0.1` inside Colab; the public link goes to the gate, never directly to Ollama.
- The key is compared in constant time, is never written to the gate's log, and is not passed on to Ollama.
- `GET /health` is the only path that works without a key; it reveals nothing about the model.
- Never put the key in code, documents or chat; keep it in `.env` (which must not be committed).

## Changing the notebook

Edit `auth_proxy.py`, `worker_cell.py` or `SETTINGS` in `build_notebook.py` — never the `.ipynb` — then:

    python colab/build_notebook.py

## Tests (run on your PC, no GPU needed)

    python -m unittest colab/tests/test_auth_proxy.py -v

Uses a fake Ollama to check: no key / wrong key refused, refused requests never reach the model, the key is not
forwarded, answers are streamed (not held back until finished), model-server-down gives 502, short keys rejected.
