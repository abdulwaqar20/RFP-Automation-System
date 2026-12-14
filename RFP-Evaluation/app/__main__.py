"""python -m app [--port 8000]  — starts the web app on this computer only (127.0.0.1)."""
import argparse

import uvicorn

parser = argparse.ArgumentParser(prog="app")
parser.add_argument("--port", type=int, default=8000)
args = parser.parse_args()
print(f"Open http://127.0.0.1:{args.port} in your browser (Ctrl+C to stop)")
uvicorn.run("app.main:app", host="127.0.0.1", port=args.port)
