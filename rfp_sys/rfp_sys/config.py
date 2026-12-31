"""Phase 1 - central configuration.

Everything tunable lives here or in a .env file. Nothing else in the project
should hard-code URLs, model names or paths.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]   # project root (folder holding .env, data/)
def _load_dotenv(path: Path) -> None:
    """Tiny .env loader (no dependency). Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class LLMConfig:
    # Model server reached by URL (Modal, or a tunnel). Keep the URL and key in .env.
    # backend: "ollama" (default) or "vllm" (OpenAI-compatible server: `vllm serve <model> --port 8000`).
    backend: str = _env("LLM_BACKEND", "ollama").lower()
    base_url: str = _env("BASE_URL", "http://localhost:11434").rstrip("/")   # also used for vLLM
    model: str = _env("LLM_MODEL", "qwen3:14b")
    # Qwen3 "thinking" is slow; off by default for extraction/verification.
    think: bool = _env("LLM_THINK", "false").lower() == "true"
    temperature: float = float(_env("LLM_TEMPERATURE", "0.1"))
    num_ctx: int = int(_env("LLM_NUM_CTX", "8192"))
    timeout_s: int = int(_env("LLM_TIMEOUT_S", "300"))
    workers: int = max(1, int(_env("LLM_WORKERS", "1")))   # parallel LLM calls (use >1 with vLLM only)
    api_key: str = _env("LLM_API_KEY", "")                # vLLM --api-key, if you started it with one
    # Extra headers some tunnels need, e.g. ngrok's browser-warning bypass.
    extra_headers: dict = field(default_factory=dict)


@dataclass(frozen=True)
class EmbeddingConfig:
    model_name: str = _env("EMBED_MODEL", "BAAI/bge-m3")
    dim: int = 1024  # BGE-M3 dense dimension
    batch_size: int = int(_env("EMBED_BATCH", "16"))
    device: str = _env("EMBED_DEVICE", "cpu")  # "cuda" if you have a GPU (local model only)
    # Remote embedding server (Modal). Empty = run the model on this computer.
    base_url: str = _env("EMBED_BASE_URL", "").rstrip("/")
    path: str = _env("EMBED_PATH", "/v1/embeddings")          # OpenAI-style route
    api_key: str = _env("EMBED_API_KEY", "") or _env("LLM_API_KEY", "")
    timeout_s: int = int(_env("EMBED_TIMEOUT_S", "300"))


@dataclass(frozen=True)
class RetrievalConfig:
    dense_top_k: int = 30
    bm25_top_k: int = 30
    rrf_k: int = 60          # standard RRF constant
    final_top_k: int = 8


@dataclass(frozen=True)
class ChunkConfig:
    target_tokens: int = 350
    max_tokens: int = 600
    overlap_tokens: int = 40


@dataclass(frozen=True)
class SemanticConfig:
    """Semantic fallback for requirements that no keyword rule routes (tune via .env, no code change)."""
    min_score: float = float(_env("SEM_MIN", "0.45"))      # best section must score at least this (cosine)
    min_gap: float = float(_env("SEM_GAP", "0.04"))        # and beat the 2nd-best section by at least this
    top_n: int = int(_env("SEM_TOP_N", "3"))               # sections logged per requirement
    examples: int = int(_env("SEM_EXAMPLES", "2"))         # already-placed example requirements per section
    example_pool: int = int(_env("SEM_EXAMPLE_POOL", "6")) # candidates the examples are picked from
    # Routing check: requirements the keyword rules already placed are re-scored against all sections.
    verify: str = _env("SEM_VERIFY_SECTIONS", "all")       # "all", "none", or a list such as "1.4,4.1"
    centroid_weight: float = float(_env("SEM_CENTROID_WEIGHT", "1.0"))  # weight of a section's own placed requirements


@dataclass(frozen=True)
class GenerateConfig:
    repeat_max: float = float(_env("REPEAT_MAX", "0.6"))   # a sentence this similar to an earlier section's is dropped
    parallel_sections: int = max(1, int(_env("GEN_PARALLEL_SECTIONS", "3")))  # subsections written at once (shown in order)
    skip_empty: bool = _env("SKIP_EMPTY_SECTIONS", "true").lower() == "true"  # no requirements + no instruction = no LLM call


@dataclass(frozen=True)
class Settings:
    llm: LLMConfig = field(default_factory=LLMConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    chunking: ChunkConfig = field(default_factory=ChunkConfig)
    semantic: SemanticConfig = field(default_factory=SemanticConfig)
    generate: GenerateConfig = field(default_factory=GenerateConfig)
    jobs_dir: Path = Path(_env("JOBS_DIR", str(ROOT / "data" / "jobs")))
    # Optional approved knowledge base (past proposals / templates).
    kb_dir: Path = Path(_env("KB_DIR", str(ROOT / "data" / "knowledge_base")))
    # "local" = Qdrant embedded on disk (no server). Or set QDRANT_URL.
    qdrant_url: str = _env("QDRANT_URL", "")


SETTINGS = Settings()