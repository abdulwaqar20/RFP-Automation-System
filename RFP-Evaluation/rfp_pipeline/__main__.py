"""Command line:  python -m rfp_pipeline <rfp.pdf> [--out output]

Writes <name>.json (everything, machine-readable) and <name>.report.md (readable summary) to the output folder.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .pipeline import run
from .report import render


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rfp_pipeline", description="Extract eligibility and evaluation "
                                     "criteria from an RFP PDF, with page references.")
    parser.add_argument("pdf", type=Path, help="RFP PDF file")
    parser.add_argument("--out", type=Path, default=Path("output"), help="output folder (default: output)")
    parser.add_argument("--no-ocr", action="store_true", help="skip OCR of scanned pages (fast, text layer only)")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles can't print every character in tender text
        stream.reconfigure(errors="replace")
    if not args.pdf.is_file():
        parser.error(f"file not found: {args.pdf}")

    start = time.perf_counter()
    result = run(args.pdf, ocr=not args.no_ocr)
    args.out.mkdir(parents=True, exist_ok=True)
    stem = args.pdf.stem
    json_path = args.out / f"{stem}.json"
    report_path = args.out / f"{stem}.report.md"
    json_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    report_path.write_text(render(result), encoding="utf-8")

    findings = result["findings"]
    conflicts = sum(1 for f in findings if any(fl.startswith("conflict") for fl in f["flags"]))
    print(f"{result['document']['page_count']} pages, profile {result['profile']}, {len(findings)} findings "
          f"({conflicts} conflict(s)), {len(result['candidates'])} candidates — {time.perf_counter() - start:.1f}s")
    for w in result["processing"]["warnings"]:
        print(f"WARNING: {w}")
    print(f"Wrote {json_path}\nWrote {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
