import subprocess

import modal

MODEL_ID = "Qwen/Qwen3-14B"
PORT = 8000

app = modal.App("rfp-qwen3")
model_cache = modal.Volume.from_name("rfp-hf-cache", create_if_missing=True)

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
    gpu="L40S",
    volumes={"/hf-cache": model_cache},
    min_containers=1,
    max_containers=1,          # a second GPU starts when the first is full
    scaledown_window=120,      # stays warm between steps
)
@modal.concurrent(max_inputs=16)
@modal.web_server(PORT, startup_timeout=1200, requires_proxy_auth=True)
def serve():
    subprocess.Popen(
        [
            "vllm", "serve", MODEL_ID,
            "--served-model-name", "qwen3-14b",
            "--host", "0.0.0.0",
            "--port", str(PORT),
            "--max-model-len", "16384",
            "--max-num-seqs", "16",
            "--quantization", "fp8",
            "--enable-prefix-caching",
            "--gpu-memory-utilization", "0.92",
            "--default-chat-template-kwargs", '{"enable_thinking": false}',
        ]
    )