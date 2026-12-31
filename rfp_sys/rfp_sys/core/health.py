"""Phase 1 - verify the stack is reachable before any real work starts.

Uses only the standard library for the vllm check so it works before
`pip install`.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from rfp_sys.config import SETTINGS


def _request(path: str, payload: dict | None = None, timeout: int = 30) -> dict:
    cfg = SETTINGS.llm
    headers = {"Content-Type": "application/json", **cfg.extra_headers}
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(cfg.base_url + path, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def check_ollama() -> tuple[bool, str]:
    """Tunnel reachable? Model available? Can it answer?  (Ollama or vLLM, by LLM_BACKEND.)"""
    cfg = SETTINGS.llm
    vllm = cfg.backend == "vllm"
    label = "vLLM" if vllm else "Ollama"
    if vllm and cfg.api_key:
        cfg.extra_headers["Authorization"] = f"Bearer {cfg.api_key}"
    try:
        tags = _request("/v1/models" if vllm else "/api/tags")
    except urllib.error.URLError as e:
        return False, (f"Cannot reach {cfg.base_url} ({e.reason}). "
                       "The model server may be stopped or redeployed - check BASE_URL in .env.")
    except Exception as e:
        return False, f"Unexpected error talking to {label}: {e}"

    names = [m["id"] for m in tags.get("data", [])] if vllm else [m["name"] for m in tags.get("models", [])]
    if not any(n == cfg.model or n == cfg.model + ":latest" for n in names):
        return False, (f"Model '{cfg.model}' not found on server. Available: {names}. "
                       + ("Set LLM_MODEL to the name vLLM serves." if vllm else f"Run `ollama pull {cfg.model}` on the server."))

    try:
        if vllm:
            out = _request("/v1/chat/completions", {
                "model": cfg.model, "temperature": 0, "max_tokens": 8,
                "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
                "chat_template_kwargs": {"enable_thinking": False}}, timeout=cfg.timeout_s)
            reply = out["choices"][0]["message"]["content"].strip()
        else:
            out = _request("/api/chat", {
                "model": cfg.model,
                "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
                "stream": False, "think": False,
                "options": {"temperature": 0, "num_ctx": cfg.num_ctx, "num_predict": 8},
            }, timeout=cfg.timeout_s)
            reply = out.get("message", {}).get("content", "").strip()
    except Exception as e:
        return False, f"Model is listed but chat failed: {e}"
    return True, f"{label} OK ({cfg.model}), test reply: {reply!r}"


def check_embeddings() -> tuple[bool, str]:
    cfg = SETTINGS.embedding
    if cfg.base_url:                                   # remote server: embed one short text for real
        try:
            from rfp_sys.pipeline.index import embed_texts
            v = embed_texts(["health check"])
        except Exception as e:
            return False, f"Embedding server {cfg.base_url} failed: {e}"
        if int(v.shape[1]) != cfg.dim:
            return False, f"Embedding server returned {v.shape[1]} dimensions, expected {cfg.dim} ({cfg.model_name})."
        return True, f"Embedding server OK ({cfg.model_name}, {v.shape[1]} dimensions)"
    try:
        import sentence_transformers  # noqa: F401
    except ImportError:
        try:
            import FlagEmbedding  # noqa: F401
        except ImportError:
            return False, "Neither sentence-transformers nor FlagEmbedding installed (needed for BGE-M3)."
    return True, f"Embedding library present (model: {SETTINGS.embedding.model_name})"


def check_qdrant() -> tuple[bool, str]:
    try:
        from qdrant_client import QdrantClient
    except ImportError:
        return False, "qdrant-client not installed."
    try:
        if SETTINGS.qdrant_url:
            QdrantClient(url=SETTINGS.qdrant_url).get_collections()
            return True, f"Qdrant server OK ({SETTINGS.qdrant_url})"
        QdrantClient(":memory:")
        return True, "Qdrant embedded/local mode OK"
    except Exception as e:
        return False, f"Qdrant check failed: {e}"


def check_bm25() -> tuple[bool, str]:
    try:
        import rank_bm25  # noqa: F401
        return True, "rank_bm25 OK"
    except ImportError:
        return False, "rank-bm25 not installed."


def check_parser() -> tuple[bool, str]:
    try:
        import fitz  # noqa: F401
        return True, "PyMuPDF OK"
    except ImportError:
        return False, "PyMuPDF not installed."


def run_all() -> bool:
    checks = [("LLM server", check_ollama), ("Embeddings (BGE-M3)", check_embeddings),
              ("Vector DB (Qdrant)", check_qdrant), ("BM25", check_bm25), ("PDF parser", check_parser)]
    ok_all = True
    for name, fn in checks:
        ok, msg = fn()
        ok_all &= ok
        print(f"[{'OK' if ok else 'FAIL'}] {name}: {msg}")
    return ok_all