"""Serve dense BGE-M3 embeddings on Modal at /v1/embeddings."""

import subprocess

import modal

MODEL_ID = "BAAI/bge-m3"
PORT = 8000

app = modal.App("rfp-embeddings")
model_cache = modal.Volume.from_name("rfp-embedding-cache", create_if_missing=True)

image = (
    modal.Image.from_registry(
        "nvidia/cuda:12.9.0-devel-ubuntu22.04", add_python="3.12"
    )
    .entrypoint([])
    .uv_pip_install("vllm==0.21.0", "transformers==5.8.1")
    .env({"HF_HOME": "/hf-cache"})
)


@app.function(
    image=image,
    gpu="L4",
    volumes={"/hf-cache": model_cache},
    min_containers=1,
    max_containers=1,
    scaledown_window=120,
)
@modal.concurrent(max_inputs=4)
@modal.web_server(PORT, startup_timeout=1200, requires_proxy_auth=True)
def serve():
    subprocess.Popen(
        [
            "vllm",
            "serve",
            MODEL_ID,
            "--host",
            "0.0.0.0",
            "--port",
            str(PORT),
            "--runner",
            "pooling",
            "--hf-overrides",
            '{"architectures": ["BgeM3EmbeddingModel"]}',
            "--pooler-config",
            '{"task": "embed"}',
            "--max-model-len",
            "8192",
        ]
    )
