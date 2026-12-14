"""Phase 5 - hybrid retrieval: dense (BGE-M3 / Qdrant) + BM25, fused with RRF.

    with HybridRetriever(project) as r:
        hits = r.search("bid security amount", top_k=8)

Each hit is the chunk (text, pages, section_path ...) plus its scores and the rank
it had in each list, so every retrieved passage keeps its source reference.
"""
from __future__ import annotations

import json
from pathlib import Path

from rfp_sys.config import SETTINGS
from rfp_sys.pipeline.index import collection_name, embed_texts, load_bm25, open_qdrant, tokenize


def rrf_fuse(rankings: dict[str, list[str]], k: int = 60,
             weights: dict[str, float] | None = None) -> dict[str, dict]:
    """Reciprocal Rank Fusion: score(d) = sum_over_lists  w / (k + rank_in_list)."""
    fused: dict[str, dict] = {}
    for name, ids in rankings.items():
        w = (weights or {}).get(name, 1.0)
        for rank, cid in enumerate(ids, start=1):
            d = fused.setdefault(cid, {"score": 0.0, "ranks": {}})
            d["score"] += w / (k + rank)
            d["ranks"][name] = rank
    return fused


def source_ref(chunk: dict) -> str:
    pages = (f"p.{chunk['page_start']}" if chunk["page_start"] == chunk["page_end"]
             else f"pp.{chunk['page_start']}-{chunk['page_end']}")
    return f"{pages} | {' > '.join(chunk['section_path']) or '(no section)'}"


class HybridRetriever:
    def __init__(self, project):
        self.project = project
        cfg = SETTINGS.retrieval
        self.cfg = cfg
        self.chunks: dict[str, dict] = {}
        with project.path("chunks", "chunks.jsonl").open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    c = json.loads(line)
                    self.chunks[c["chunk_id"]] = c
        self.bm25, self.bm25_ids = load_bm25(project)
        self.client = open_qdrant(project)
        self.collection = collection_name(project.job_id)

    # context-manager so the embedded Qdrant folder lock is always released
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass

    # ------------------------------------------------------------ rankers
    def _dense(self, query: str, k: int) -> list[tuple[str, float]]:
        vec = embed_texts([query])[0].tolist()
        try:
            res = self.client.query_points(self.collection, query=vec, limit=k,
                                           with_payload=["chunk_id"]).points
        except AttributeError:                         # older qdrant-client
            res = self.client.search(self.collection, query_vector=vec, limit=k,
                                     with_payload=["chunk_id"])
        return [(p.payload["chunk_id"], float(p.score)) for p in res]

    def _bm25(self, query: str, k: int) -> list[tuple[str, float]]:
        scores = self.bm25.get_scores(tokenize(query))
        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:k]
        return [(self.bm25_ids[i], float(scores[i])) for i in order if scores[i] > 0]

    # ------------------------------------------------------------- search
    def search(self, query: str, top_k: int | None = None, mode: str = "hybrid",
               part: str | None = None, chunk_type: str | None = None,
               pages: tuple[int, int] | None = None) -> list[dict]:
        """mode: 'hybrid' (default), 'dense' or 'bm25' - the single modes are for comparing.
        Filters: part (top-level section name, substring), chunk_type, pages (first, last)."""
        top_k = top_k or self.cfg.final_top_k
        filtered = bool(part or chunk_type or pages)
        dk = min(len(self.chunks), self.cfg.dense_top_k * (5 if filtered else 1))
        bk = min(len(self.chunks), self.cfg.bm25_top_k * (5 if filtered else 1))

        def allowed(cid: str) -> bool:
            c = self.chunks[cid]
            if part and part.lower() not in c["part"].lower():
                return False
            if chunk_type and c["chunk_type"] != chunk_type:
                return False
            if pages and (c["page_end"] < pages[0] or c["page_start"] > pages[1]):
                return False
            return True

        dense = self._dense(query, dk) if mode in ("hybrid", "dense") else []
        sparse = self._bm25(query, bk) if mode in ("hybrid", "bm25") else []
        dense = [(c, s) for c, s in dense if allowed(c)][: self.cfg.dense_top_k]
        sparse = [(c, s) for c, s in sparse if allowed(c)][: self.cfg.bm25_top_k]

        fused = rrf_fuse({"dense": [c for c, _ in dense], "bm25": [c for c, _ in sparse]},
                         k=self.cfg.rrf_k)
        dscore, bscore = dict(dense), dict(sparse)
        ranked = sorted(fused.items(), key=lambda kv: kv[1]["score"], reverse=True)[:top_k]

        hits = []
        for cid, info in ranked:
            c = self.chunks[cid]
            hits.append({**c, "rrf": round(info["score"], 5),
                         "dense_rank": info["ranks"].get("dense"),
                         "bm25_rank": info["ranks"].get("bm25"),
                         "dense_score": round(dscore[cid], 4) if cid in dscore else None,
                         "bm25_score": round(bscore[cid], 3) if cid in bscore else None,
                         "source": source_ref(c)})
        return hits


def format_context(hits: list[dict], max_chars: int = 12000) -> str:
    """Evidence block for an LLM prompt: numbered, each with its source reference."""
    parts, used = [], 0
    for i, h in enumerate(hits, start=1):
        block = f"[S{i}] ({h['source']})\n{h['text']}"
        if used + len(block) > max_chars and parts:
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)