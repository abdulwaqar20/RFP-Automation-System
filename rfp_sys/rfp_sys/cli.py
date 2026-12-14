"""Phase 1 CLI.

    python cli.py check                      # verify tunnel, models, DBs
    python cli.py init path/to/rfp.pdf       # create a job folder + manifest
    python cli.py kb [--preview]             # map the SCS knowledge base to the proposal structure
    python cli.py run <job> <stage>          # ingest | chunk | index | requirements | generate | assemble
    python cli.py search <job> "query"       # test hybrid retrieval
    python cli.py jobs                       # list jobs
    python cli.py status <job_id>            # show stage status / what resumes next
"""
from __future__ import annotations

import argparse
import sys

from rfp_sys.core.health import run_all
from rfp_sys.core.project import Project


def cmd_init(args) -> int:
    p = Project.create(args.rfp, name=args.name)
    print(f"Created job: {p.job_id}\nFolder: {p.dir}")
    return 0


def cmd_status(args) -> int:
    p = Project.open(args.job)
    m = p.manifest
    print(f"Job: {p.job_id}")
    print(f"RFP: {m.data['rfp']['file_name']} (sha256 {m.data['rfp']['sha256'][:12]}...)")
    for stage, st in m.data["stages"].items():
        extra = f"  ! {st['error']}" if st.get("error") else ""
        print(f"  {stage:<13} {st['status']}{extra}")
    print(f"Resumes at: {m.next_stage() or 'nothing (all done)'}")
    return 0


def cmd_run(args) -> int:
    p = Project.open(args.job)
    # asked for fresh text: forget the saved LLM answers
    if args.stage in ("requirements", "generate") and (args.redo or args.force) and not args.dry_run:
        from rfp_sys.core.llm import clear_cache
        clear_cache()
    if args.stage == "ingest":
        from rfp_sys.pipeline.ingest import ingest
        p.run_stage("ingest", ingest, force=args.force)
    elif args.stage == "chunk":
        from rfp_sys.pipeline.chunk import chunk
        p.run_stage("chunk", chunk, force=args.force)
    elif args.stage == "requirements":
        from rfp_sys.pipeline.extract import extract_requirements, plan
        if args.dry_run:
            plan(p, args.include_all)
            return 0
        if args.limit:        # trial run: do the work but do not mark the stage as done
            extract_requirements(p, limit=args.limit, include_all=args.include_all)
            return 0
        p.run_stage("requirements",
                    lambda pr: extract_requirements(pr, include_all=args.include_all),
                    force=args.force)
    elif args.stage == "generate":
        from rfp_sys.proposal.proposal import print_plan, run_generate
        if args.dry_run or args.replan or args.apply_semantic:
            print_plan(p, replan=args.replan, apply_semantic=args.apply_semantic)
            if args.dry_run or not args.redo:      # plan only; with --redo, go on and write
                return 0
        if args.limit or args.section:     # partial run: never marks the stage as done
            p.manifest.reset("assemble")          # the Word file is now out of date
            run_generate(p, sections=args.section, limit=args.limit, redo=args.redo)
            return 0
        def write(pr):
            pr.manifest.reset("assemble")
            return run_generate(pr, redo=args.redo)
        p.run_stage("generate", write, force=args.force)
    elif args.stage == "assemble":
        from rfp_sys.proposal.proposal import assemble_docx
        p.run_stage("assemble", assemble_docx, force=True)   # always rebuilt, and recorded
    elif args.stage == "index":
        from rfp_sys.pipeline.index import index
        p.run_stage("index", index, force=args.force)
    else:
        print(f"Stage '{args.stage}' is not implemented yet")
        return 1
    return 0


def cmd_search(args) -> int:
    from rfp_sys.pipeline.retrieval import HybridRetriever
    p = Project.open(args.job)
    with HybridRetriever(p) as r:
        hits = r.search(args.query, top_k=args.k, mode=args.mode, part=args.part)
    for i, h in enumerate(hits, start=1):
        print(f"\n#{i}  rrf={h['rrf']}  dense_rank={h['dense_rank']}  bm25_rank={h['bm25_rank']}  "
              f"[{h['chunk_id']}, {h['chunk_type']}]")
        print(f"    {h['source']}")
        print("    " + h["text"][: args.chars].replace("\n", " "))
    if not hits:
        print("No results.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="rfp")
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("search"); q.add_argument("job"); q.add_argument("query")
    q.add_argument("--k", type=int, default=5)
    q.add_argument("--mode", choices=["hybrid", "dense", "bm25"], default="hybrid")
    q.add_argument("--part", help="only chunks whose top-level section contains this text")
    q.add_argument("--chars", type=int, default=220, help="snippet length to print")
    r = sub.add_parser("run"); r.add_argument("job"); r.add_argument("stage")
    r.add_argument("--force", action="store_true")
    r.add_argument("--limit", type=int, help="requirements stage: only the first N chunks (test run)")
    r.add_argument("--include-all", action="store_true",
                   help="requirements stage: also read ITB/GCC/SCC/forms sections")
    r.add_argument("--dry-run", action="store_true", help="requirements/generate: show the plan only")
    r.add_argument("--replan", action="store_true", help="generate: rebuild proposal/mapping.json")
    r.add_argument("--apply-semantic", action="store_true",
                   help="generate: actually place requirements chosen by the semantic fallback (default: dry-run report only)")
    r.add_argument("--redo", action="store_true", help="generate: rewrite subsections even if inputs are unchanged")
    r.add_argument("--section", action="append",
                   help="generate: only sections whose title contains this text (repeatable)")
    k = sub.add_parser("kb")
    k.add_argument("--force", action="store_true", help="rebuild kb_map.json, discarding edited targets")
    k.add_argument("--preview", action="store_true", help="assemble kb_preview.docx and verify the copy")
    sub.add_parser("check")
    i = sub.add_parser("init"); i.add_argument("rfp"); i.add_argument("--name")
    sub.add_parser("jobs")
    s = sub.add_parser("status"); s.add_argument("job")
    args = ap.parse_args()

    if args.cmd == "check":
        return 0 if run_all() else 1
    if args.cmd == "kb":
        from rfp_sys.proposal.kb import run_cli
        return run_cli(args.force, args.preview)
    if args.cmd == "init":
        return cmd_init(args)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "search":
        return cmd_search(args)
    if args.cmd == "jobs":
        print("\n".join(Project.list_jobs()) or "(no jobs yet)")
        return 0
    return cmd_status(args)


if __name__ == "__main__":
    sys.exit(main())