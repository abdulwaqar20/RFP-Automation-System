"""Evidence sources for the writer.

The writer never talks to an index directly. It asks every available
EvidenceSource for passages and gets back plain dicts:

    {"kind": "rfp" | "kb", "chunk_id": ..., "label": "pp.34 | Section > Sub", "text": ...}

Today there is one source: the RFP of the current job (hybrid retrieval).
Approved company material is added later by implementing KBSource below
(ingest PDF/DOCX -> chunk -> index into SETTINGS.kb_dir, then retrieve from it).
Nothing in generate.py has to change: it already shows KB passages in a separate
block of the prompt and only allows company facts that come from that block.
"""
from __future__ import annotations


class EvidenceSource:
    kind = "base"

    def retrieve(self, query: str, top_k: int) -> list[dict]:
        raise NotImplementedError

    def get_chunks(self, chunk_ids: list[str]) -> list[dict]:
        return []

    def scan(self, pattern: str, max_items: int = 8) -> list[dict]:
        """Exact (regex) sentence lookup, for facts that must never be missed."""
        return []

    def close(self) -> None:
        pass


class RFPSource(EvidenceSource):
    """The tender itself: hybrid (BGE-M3 + BM25 + RRF) retrieval over the job's index."""
    kind = "rfp"

    def __init__(self, project):
        from rfp_sys.pipeline.retrieval import HybridRetriever
        self._r = HybridRetriever(project)

    @staticmethod
    def _ev(c: dict) -> dict:
        from rfp_sys.pipeline.retrieval import source_ref
        return {"kind": "rfp", "chunk_id": c["chunk_id"], "label": source_ref(c), "text": c["text"]}

    def retrieve(self, query: str, top_k: int) -> list[dict]:
        return [self._ev(h) for h in self._r.search(query, top_k=top_k)]

    def get_chunks(self, chunk_ids: list[str]) -> list[dict]:
        return [self._ev(self._r.chunks[i]) for i in chunk_ids if i in self._r.chunks]

    def scan(self, pattern: str, max_items: int = 8) -> list[dict]:
        import re
        from rfp_sys.pipeline.retrieval import source_ref
        rx, out, seen = re.compile(pattern, re.I), [], set()
        for c in self._r.chunks.values():                    # document order
            for s in re.split(r"(?<=[.!?])\s+|\n", c["text"]):
                s = s.strip()
                if len(s) > 25 and rx.search(s) and s not in seen:
                    seen.add(s)
                    out.append({"kind": "rfp", "chunk_id": c["chunk_id"],
                                "label": source_ref(c), "text": s[:400]})
        return out[:max_items]

    def close(self) -> None:
        self._r.close()


class KBSource(EvidenceSource):
    """Approved company knowledge base (NOT IMPLEMENTED YET - placeholder contract).

    Plan for adding it, with no change to the generator:
      1. kb ingest: parse each PDF/DOCX in SETTINGS.kb_dir (ingest.py already handles PDF;
         add a python-docx branch), chunk it with chunk.py, index it with index.py into
         SETTINGS.kb_dir / "index" (own Qdrant collection + BM25 file).
      2. chunk records use the same fields as RFP chunks plus "doc_title".
      3. retrieve() runs the same hybrid search over that index and returns
         {"kind": "kb", "chunk_id", "label": "<doc title> p.N", "text"}.
    Until retrieve() is implemented, available() is False and no KB block reaches the prompt.
    """
    kind = "kb"

    @staticmethod
    def available() -> bool:
        return False                      # retrieve() is not implemented yet, even if an index exists

    def retrieve(self, query: str, top_k: int) -> list[dict]:
        raise NotImplementedError("Knowledge-base retrieval is not implemented yet")


def open_sources(project) -> list[EvidenceSource]:
    sources: list[EvidenceSource] = [RFPSource(project)]
    if KBSource.available():
        sources.append(KBSource())
    return sources


def build_evidence(sources: list[EvidenceSource], title: str, batch: list[dict],
                   max_chars: int = 7000, per_chunk_chars: int = 1800,
                   per_source_k: int = 4) -> list[dict]:
    """Evidence for one batch of requirements, numbered R1.. (RFP) and K1.. (KB):
       1) the RFP chunks the requirements were extracted from (precise context),
       2) hybrid-retrieval hits from every source (cross-references, related clauses)."""
    evidence: list[dict] = []
    seen: set[tuple[str, str]] = set()
    used = 0
    counters = {"rfp": 0, "kb": 0}

    def add(ev: dict) -> None:
        nonlocal used
        key = (ev["kind"], ev["chunk_id"])
        if key in seen or used >= max_chars:
            return
        seen.add(key)
        text = ev["text"][:per_chunk_chars]
        counters[ev["kind"]] += 1
        prefix = "R" if ev["kind"] == "rfp" else "K"
        evidence.append({**ev, "id": f"{prefix}{counters[ev['kind']]}", "text": text})
        used += len(text)

    rfp = next((s for s in sources if s.kind == "rfp"), None)
    if rfp:
        own: list[str] = []
        for r in batch:
            for s in r["sources"]:
                if s["chunk_id"] not in own:
                    own.append(s["chunk_id"])
        for ev in rfp.get_chunks(own[:3]):
            add(ev)
    query = title + ". " + " ".join(r["text"][:200] for r in batch[:4])
    for s in sources:
        for ev in s.retrieve(query, per_source_k):
            add(ev)
    return evidence