"""Writes colab/RFP_Model_Worker.ipynb from colab/auth_proxy.py and colab/worker_cell.py.

    python colab/build_notebook.py

Edit those two files (or SETTINGS below), never the .ipynb, then run this again.
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

SETTINGS = '''# Settings
MODEL = "qwen2.5:14b"          # same model as the Resume Analyzer worker
CONTEXT_LENGTH = 16384         # tokens per request (prompt + answer)
PARALLEL = 2                   # requests answered at the same time (T4, 15 GB)
SHARED_DIR = "/content/drive/MyDrive/resume_model_worker"   # model cache shared with the Resume Analyzer (~9 GB, downloaded once)
RFP_DIR = "/content/drive/MyDrive/rfp_model_worker"         # this worker's API key
NEW_KEY = False                # True = make a new API key (the old one stops working); set back to False afterwards
'''

INTRO = (
    "# RFP Evaluation Pipeline: model worker\n\n"
    "Runs the AI model on the Colab GPU and gives it a public link **protected by an API key**. "
    "The pipeline itself runs on your PC.\n\n"
    "1. **Runtime > Change runtime type > T4 GPU** (once).\n"
    "2. **Runtime > Run all**, and allow Google Drive access (the model and the key are kept there).\n"
    "3. Copy the lines it prints into the pipeline's `.env`.\n\n"
    "The model is shared with the Resume Analyzer worker, so it is not downloaded again. "
    "Start-up takes about 3-4 minutes."
)


def cell(kind: str, source: str) -> dict:
    c = {"cell_type": kind, "metadata": {}, "source": source.splitlines(keepends=True)}
    if kind == "code":
        c.update(execution_count=None, outputs=[])
    return c


def main() -> None:
    gate = "%%writefile /content/auth_proxy.py\n" + (HERE / "auth_proxy.py").read_text(encoding="utf-8")
    nb = {
        "nbformat": 4, "nbformat_minor": 0,
        "cells": [
            cell("markdown", INTRO),
            cell("code", SETTINGS),
            cell("code", gate),
            cell("code", (HERE / "worker_cell.py").read_text(encoding="utf-8")),
        ],
        "metadata": {"accelerator": "GPU", "colab": {"provenance": [], "gpuType": "T4"},
                     "kernelspec": {"name": "python3", "display_name": "Python 3"}},
    }
    out = HERE / "RFP_Model_Worker.ipynb"
    out.write_text(json.dumps(nb, indent=1), encoding="utf-8")
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
