import os
import time
import asyncio
import httpx
from dotenv import load_dotenv, find_dotenv

load_dotenv(r"D:\SCS-Internship\rfp_automation\rfp_sys\.env")

BASE_URL = os.getenv("BASE_URL", "").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen3-14b")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")

EMBED_BASE_URL = os.getenv("EMBED_BASE_URL", "").rstrip("/")
EMBED_PATH = os.getenv("EMBED_PATH", "/v1/embeddings")
EMBED_MODEL = os.getenv("EMBED_MODEL", "BAAI/bge-m3")

headers = {"Content-Type": "application/json"}
if "." in LLM_API_KEY and LLM_API_KEY.startswith("wk-"):
    token_id, token_secret = LLM_API_KEY.split(".", 1)
    headers["Modal-Key"] = token_id
    headers["Modal-Secret"] = token_secret
elif LLM_API_KEY:
    headers["Authorization"] = f"Bearer {LLM_API_KEY}"


async def load_llm(client: httpx.AsyncClient):
    url = f"{BASE_URL}/v1/chat/completions" if not BASE_URL.endswith("/v1") else f"{BASE_URL}/chat/completions"
    payload = {
        "model": LLM_MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
    }
    t0 = time.time()
    resp = await client.post(url, headers=headers, json=payload)
    resp.raise_for_status()
    print(f"Qwen3-14B loaded ({time.time() - t0:.1f}s)")


async def load_embed(client: httpx.AsyncClient):
    url = f"{EMBED_BASE_URL}{EMBED_PATH}"
    payload = {"model": EMBED_MODEL, "input": ["ping"]}
    t0 = time.time()
    resp = await client.post(url, headers=headers, json=payload)
    resp.raise_for_status()
    print(f"BGE-M3 loaded ({time.time() - t0:.1f}s)")


async def main():
    print("Loading Modal models...")
    async with httpx.AsyncClient(timeout=300.0, follow_redirects=True) as client:
        await asyncio.gather(load_llm(client), load_embed(client))
    print("OK")


if __name__ == "__main__":
    asyncio.run(main())
