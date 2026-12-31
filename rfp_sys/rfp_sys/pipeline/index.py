"""Phase 4 - build the two indexes over the same chunks.

    dense : BGE-M3 embeddings (embed_text) -> Qdrant collection
    sparse: BM25 over the same embed_text (keeps IDs, versions, standards searchable)

Both are keyed by chunk_id, so a hit in either index maps back to the same chunk.

Files written under <job>/index/:
    embeddings.npy + embeddings_meta.json   (cache: re-running skips re-embedding)
    qdrant/                                 (embedded Qdrant storage, unless QDRANT_URL is set)
    bm25/bm25.json                          (tokenised corpus; BM25 is rebuilt from it on load)
    index_report.json
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache

from rfp_sys.config import SETTINGS

# ------------------------------------------------------------- BM25 tokenizer
# Keeps identifiers whole ("v2.0", "e-bidding", "iso-27001", "rs.100") and also
# adds their parts, so both "e-bidding" and "bidding" match.
TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-./_][a-z0-9]+)*")
SPLIT_RE = re.compile(r"[-./_]")
STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have", "in", "is",
    "it", "of", "on", "or", "shall", "that", "the", "to", "will", "with", "this", "which",
}


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for tok in TOKEN_RE.findall(text.lower()):
        if tok in STOP:
            continue
        out.append(tok)
        if SPLIT_RE.search(tok):
            out.extend(p for p in SPLIT_RE.split(tok)
                       if len(p) >= 2 and p not in STOP)
    return out


# ------------------------------------------------------------------ embeddings
@lru_cache(maxsize=1)
def get_embedder():
    from sentence_transformers import SentenceTransformer
    cfg = SETTINGS.embedding
    model = SentenceTransformer(cfg.model_name, device=cfg.device)
    model.max_seq_length = 1024          # our chunks are <= ~600 tokens
    return model


def _embed_remote(texts: list[str]):
    """Vectors from the embedding server in EMBED_BASE_URL (OpenAI-style: POST {"model", "input": [...]})."""
    import time
    import urllib.error
    import urllib.request
    import numpy as np
    cfg = SETTINGS.embedding
    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    out: list = []
    step = max(1, cfg.batch_size)
    for s in range(0, len(texts), step):
        body = json.dumps({"model": cfg.model_name, "input": texts[s:s + step]}).encode()
        last: Exception | None = None
        for attempt in range(4):                       # a cold start or a brief 5xx is retried
            try:
                req = urllib.request.Request(cfg.base_url + cfg.path, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=cfg.timeout_s) as r:
                    d = json.loads(r.read().decode())
                rows = d.get("data")
                if rows is not None:                   # {"data": [{"index": 0, "embedding": [...]}]}
                    out += [x["embedding"] for x in sorted(rows, key=lambda x: x.get("index", 0))]
                else:                                  # {"embeddings": [[...]]}
                    out += d["embeddings"]
                break
            except urllib.error.HTTPError as e:
                last = e
                if e.code < 500 and e.code != 429:
                    raise RuntimeError(f"Embedding server answered HTTP {e.code}: {e.read()[:200]!r}") from e
            except (urllib.error.URLError, TimeoutError, ConnectionError, KeyError, ValueError) as e:
                last = e
            time.sleep(3 * (attempt + 1))
        else:
            raise RuntimeError(f"Embedding server unreachable or not understood after 4 tries ({last}). "
                               "Check EMBED_BASE_URL and EMBED_PATH in .env.")
    v = np.asarray(out, dtype="float32")
    return v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)


def embed_texts(texts: list[str], progress: bool | None = None):
    """Normalised dense vectors (cosine == dot product). Used for chunks and queries."""
    if SETTINGS.embedding.base_url:
        return _embed_remote(texts)
    return get_embedder().encode(
        texts, batch_size=SETTINGS.embedding.batch_size, normalize_embeddings=True,
        show_progress_bar=(len(texts) > 8) if progress is None else progress, convert_to_numpy=True)


# ---------------------------------------------------------------------- Qdrant
def collection_name(job_id: str) -> str:
    return f"rfp_{job_id}"


def open_qdrant(project):
    from qdrant_client import QdrantClient
    if SETTINGS.qdrant_url:
        return QdrantClient(url=SETTINGS.qdrant_url)
    return QdrantClient(path=str(project.path("index", "qdrant")))


def _build_qdrant(project, chunks: list[dict], vectors) -> int:
    from qdrant_client.models import Distance, PointStruct, VectorParams
    client = open_qdrant(project)
    try:
        name = collection_name(project.job_id)
        if client.collection_exists(name):
            client.delete_collection(name)           # idempotent rebuild
        client.create_collection(
            name, vectors_config=VectorParams(size=int(vectors.shape[1]), distance=Distance.COSINE))
        keep = ("chunk_id", "page_start", "page_end", "section_path", "heading", "part",
                "chunk_type", "sections", "text")
        points = [PointStruct(id=i, vector=vectors[i].tolist(),
                              payload={k: chunks[i][k] for k in keep if k in chunks[i]})
                  for i in range(len(chunks))]
        for s in range(0, len(points), 64):
            client.upsert(collection_name=name, points=points[s:s + 64])
        return client.count(name).count
    finally:
        client.close()


# ------------------------------------------------------------------------ BM25
def _build_bm25(project, chunks: list[dict]) -> dict:
    tokens = [tokenize(c["embed_text"]) for c in chunks]
    path = project.path("index", "bm25", "bm25.json")
    path.write_text(json.dumps({"chunk_ids": [c["chunk_id"] for c in chunks], "tokens": tokens}),
                    encoding="utf-8")
    vocab = {t for doc in tokens for t in doc}
    return {"docs": len(tokens), "vocab": len(vocab),
            "avg_doc_len": round(sum(map(len, tokens)) / max(len(tokens), 1), 1)}


def load_bm25(project):
    """Returns (BM25Okapi, chunk_ids) rebuilt from the saved tokens."""
    from rank_bm25 import BM25Okapi
    data = json.loads(project.path("index", "bm25", "bm25.json").read_text(encoding="utf-8"))
    return BM25Okapi(data["tokens"]), data["chunk_ids"]


# ----------------------------------------------------------------------- stage
def _signature(chunks: list[dict]) -> str:
    h = hashlib.sha256(SETTINGS.embedding.model_name.encode())
    for c in chunks:
        h.update(c["chunk_id"].encode())
        h.update(c["embed_text"].encode())
    return h.hexdigest()


def index(project) -> list[str]:
    import numpy as np

    chunks = [json.loads(l) for l in
              project.path("chunks", "chunks.jsonl").read_text(encoding="utf-8").splitlines()
              if l.strip()]
    if not chunks:
        raise RuntimeError("No chunks found - run the chunk stage first")

    out = project.path("index")
    emb_path, meta_path = out / "embeddings.npy", out / "embeddings_meta.json"
    sig = _signature(chunks)

    cached = (emb_path.exists() and meta_path.exists()
              and json.loads(meta_path.read_text())["signature"] == sig)
    if cached:
        print("Embeddings cache is current - skipping BGE-M3")
        vectors = np.load(emb_path)
    else:
        print(f"Embedding {len(chunks)} chunks with {SETTINGS.embedding.model_name} "
              f"on {SETTINGS.embedding.base_url or SETTINGS.embedding.device}...")
        vectors = embed_texts([c["embed_text"] for c in chunks])
        np.save(emb_path, vectors)
        meta_path.write_text(json.dumps({"signature": sig}), encoding="utf-8")

    n_dense = _build_qdrant(project, chunks, vectors)
    bm25 = _build_bm25(project, chunks)
    if n_dense != len(chunks) or bm25["docs"] != len(chunks):
        raise RuntimeError(f"Index mismatch: {len(chunks)} chunks, {n_dense} in Qdrant, "
                           f"{bm25['docs']} in BM25")

    (out / "index_report.json").write_text(json.dumps({
        "chunks": len(chunks), "embedding_model": SETTINGS.embedding.model_name,
        "dim": int(vectors.shape[1]), "qdrant_points": n_dense,
        "qdrant_collection": collection_name(project.job_id), "bm25": bm25,
    }, indent=2), encoding="utf-8")
    print(f"Indexed {len(chunks)} chunks: dense dim {vectors.shape[1]}, "
          f"BM25 vocab {bm25['vocab']}")
    return ["index/embeddings.npy", "index/bm25/bm25.json", "index/index_report.json"]