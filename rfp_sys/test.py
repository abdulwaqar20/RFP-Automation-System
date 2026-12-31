import os
import time
import httpx
from dotenv import load_dotenv

# .env file load karein
load_dotenv()

BASE_URL = os.getenv("BASE_URL", "").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen3-14b")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")

EMBED_BASE_URL = os.getenv("EMBED_BASE_URL", "").rstrip("/")
EMBED_PATH = os.getenv("EMBED_PATH", "/v1/embeddings")
EMBED_MODEL = os.getenv("EMBED_MODEL", "BAAI/bge-m3")

# Modal Proxy Auth headers (wk-xxx.ws-xxx ko split karke)
headers = {"Content-Type": "application/json"}
if "." in LLM_API_KEY and LLM_API_KEY.startswith("wk-"):
    token_id, token_secret = LLM_API_KEY.split(".", 1)
    headers["Modal-Key"] = token_id
    headers["Modal-Secret"] = token_secret
elif LLM_API_KEY:
    headers["Authorization"] = f"Bearer {LLM_API_KEY}"


def test_llm():
    print("\n--- 1. Testing Qwen3-14B LLM ---")
    url = f"{BASE_URL}/v1/chat/completions" if not BASE_URL.endswith("/v1") else f"{BASE_URL}/chat/completions"
    print(f"URL: {url}")
    print("Request bhej rahe hain (Cold start par 40-90 sec lag sakte hain)...")

    payload = {
        "model": LLM_MODEL,
        "messages": [{"role": "user", "content": "Assalam-o-Alaikum! Sirf 5 words mein reply do."}],
        "max_tokens": 50,
        "temperature": 0.1,
    }

    start = time.time()
    try:
        with httpx.Client(timeout=300.0, follow_redirects=True) as client:
            resp = client.post(url, headers=headers, json=payload)
            elapsed = time.time() - start
            print(f"Status Code: {resp.status_code} ({elapsed:.1f}s)")
            if resp.status_code == 200:
                reply = resp.json()["choices"][0]["message"]["content"]
                print(f"SUCCESS! Model Reply: {reply.strip()}")
            else:
                print(f"ERROR Response: {resp.text}")
    except Exception as e:
        print(f"FAILED: {e}")


def test_embeddings():
    print("\n--- 2. Testing BGE-M3 Embeddings ---")
    url = f"{EMBED_BASE_URL}{EMBED_PATH}"
    print(f"URL: {url}")
    print("Request bhej rahe hain (Cold start par 30-60 sec lag sakte hain)...")

    payload = {
        "model": EMBED_MODEL,
        "input": ["Testing Modal BGE-M3 embedding endpoint."],
    }

    start = time.time()
    try:
        with httpx.Client(timeout=300.0) as client:
            resp = client.post(url, headers=headers, json=payload)
            elapsed = time.time() - start
            print(f"Status Code: {resp.status_code} ({elapsed:.1f}s)")
            if resp.status_code == 200:
                vec = resp.json()["data"][0]["embedding"]
                print(f"SUCCESS! Embedding vector mila (Dimensions: {len(vec)})")
            else:
                print(f"ERROR Response: {resp.text}")
    except Exception as e:
        print(f"FAILED: {e}")


if __name__ == "__main__":
    if not BASE_URL or not LLM_API_KEY:
        print("ERROR: .env file mein BASE_URL ya LLM_API_KEY missing hai!")
    else:
        test_llm()
        test_embeddings()
