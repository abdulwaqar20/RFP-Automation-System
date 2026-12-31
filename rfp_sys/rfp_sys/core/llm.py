"""Thin client for the LLM server at BASE_URL (Modal or a tunnel; Ollama, or vLLM with LLM_BACKEND=vllm).

    text = chat(messages)                        # plain answer
    data = chat_json(messages, schema)           # JSON that follows a JSON schema

Answers are streamed, so a long generation keeps the connection busy and a tunnel with an
idle limit (for example Cloudflare, HTTP 524 after ~100 s) does not cut it off.
Retries cover the usual tunnel problems (timeouts, 5xx, dropped connections).
Only "server not reachable" errors say "unreachable"; the extractor stops the whole run on that
word, so a slow chunk (timeout / 524) fails alone and the other chunks carry on.
Qwen3 "thinking" is off unless LLM_THINK=true.

Live text: chat() / chat_json() accept on_text=callable. It is called with everything received so far
(a growing string) each time a piece arrives, and with "" when an attempt starts or restarts, so a
caller can show the answer while it is being written. The callback must be cheap and must not raise
(an exception inside it is ignored). Without on_text nothing changes.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request

from rfp_sys.config import SETTINGS


class LLMError(RuntimeError):
    pass


_DOWN_CODES = {502, 503, 530}      # tunnel or server is gone (not just slow)


def _build(cfg, messages, schema, temperature, think, num_predict):
    temp = cfg.temperature if temperature is None else temperature
    think = cfg.think if think is None else think
    if cfg.backend == "vllm":
        payload = {"model": cfg.model, "messages": messages, "temperature": temp,
                   "max_tokens": num_predict, "stream": True,
                   "chat_template_kwargs": {"enable_thinking": bool(think)}}     # Qwen3 thinking switch
        if schema:
            payload["response_format"] = {"type": "json_schema",
                                          "json_schema": {"name": "answer", "schema": schema}}
        return "/v1/chat/completions", payload
    payload = {"model": cfg.model, "messages": messages, "stream": True, "think": think,
               "options": {"temperature": temp, "num_ctx": cfg.num_ctx, "num_predict": num_predict}}
    if schema:
        payload["format"] = schema            # Ollama structured output
    return "/api/chat", payload


def _read_stream(cfg, resp, on_text=None) -> str:
    """Join the streamed pieces: server-sent events (vLLM) or JSON lines (Ollama)."""
    parts: list[str] = []
    seen = 0
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip()
        if cfg.backend == "vllm":
            if not line.startswith("data:"):
                continue
            line = line[5:].strip()
            if line == "[DONE]":
                break
        elif not line:
            continue
        try:
            body = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "error" in body and not body.get("choices") and not body.get("message"):
            raise LLMError(f"server error: {str(body['error'])[:200]}")
        if cfg.backend == "vllm":
            choices = body.get("choices") or [{}]
            parts.append((choices[0].get("delta") or {}).get("content") or "")
        else:
            parts.append((body.get("message") or {}).get("content") or "")
            if body.get("done"):
                break
        if on_text and len(parts) != seen:
            seen = len(parts)
            try:
                on_text("".join(parts))
            except Exception:                         # a display problem must never break generation
                on_text = None
    return "".join(parts)


def chat(messages: list[dict], *, schema: dict | None = None, temperature: float | None = None,
         think: bool | None = None, num_predict: int = 1500, retries: int = 3, on_text=None) -> str:
    cfg = SETTINGS.llm
    path, payload = _build(cfg, messages, schema, temperature, think, num_predict)
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", **cfg.extra_headers}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    name = "vLLM" if cfg.backend == "vllm" else "Ollama"

    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(cfg.base_url + path, data=data, headers=headers, method="POST")
            if on_text:
                try:
                    on_text("")                       # new attempt: drop what an earlier one showed
                except Exception:
                    on_text = None
            with urllib.request.urlopen(req, timeout=cfg.timeout_s) as r:   # timeout applies per read
                return _read_stream(cfg, r, on_text)
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 524:                         # same prompt would only time out again
                raise LLMError(f"HTTP 524 from {name}: the answer took longer than the tunnel allows") from e
            if e.code < 500 and e.code != 429:        # 4xx other than rate limit: no point retrying
                raise LLMError(f"HTTP {e.code} from {name}: {e.read()[:300]!r}") from e
        except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError,
                http.client.HTTPException) as e:
            last = e
        if attempt < retries - 1:
            time.sleep(3 * (attempt + 1))
    if isinstance(last, urllib.error.HTTPError) and last.code not in _DOWN_CODES:
        raise LLMError(f"{name} answered HTTP {last.code} {last.reason} after {retries} tries "
                       "(gateway or server error, not a dead tunnel).")
    if isinstance(last, (socket.timeout, TimeoutError)):
        raise LLMError(f"{name} timed out after {retries} tries ({last}).")
    raise LLMError(f"{name} unreachable after {retries} tries ({last}). "
                   "If the model server was redeployed, update BASE_URL in .env.")


def _strip_fences(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    # drop a leading <think>...</think> block if the model produced one
    return re.sub(r"^<think>.*?</think>\s*", "", text, flags=re.S)


# Finished answers are saved to disk, so a run that stops (GPU limit, tunnel down) does not pay
# for the same call twice. `--redo` / `--force` clear it. LLM_CACHE=false turns it off.
def _cache_dir():
    return SETTINGS.jobs_dir.parent / ".llm_cache"


def clear_cache() -> None:
    shutil.rmtree(_cache_dir(), ignore_errors=True)


def _cache_path(messages, schema, num_predict):
    if os.environ.get("LLM_CACHE", "true").lower() == "false":
        return None
    cfg = SETTINGS.llm                        # not base_url: the tunnel address changes every session
    key = json.dumps([cfg.backend, cfg.model, cfg.think, messages, schema, num_predict], sort_keys=True)
    return _cache_dir() / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def chat_json(messages: list[dict], schema: dict, *, num_predict: int = 2500, on_text=None,
              retry_bigger: bool = True) -> dict:
    """JSON answer; if it is cut off or malformed, retry once with more room."""
    path = _cache_path(messages, schema, num_predict)
    if path is not None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    last: Exception | None = None
    tries = [(0.0, num_predict), (0.2, num_predict * 2)]
    for temp, budget in tries if retry_bigger else tries[:1]:
        text = chat(messages, schema=schema, temperature=temp, num_predict=budget, on_text=on_text)
        try:
            data = json.loads(_strip_fences(text))
        except json.JSONDecodeError as e:
            last = e
            continue
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, path)
            except OSError:                   # a cache problem must never stop generation
                pass
        return data
    raise LLMError(f"Model did not return valid JSON: {last}")