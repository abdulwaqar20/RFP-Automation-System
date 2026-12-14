#!/usr/bin/env python
"""
scan_project.py - READ-ONLY scanner. Changes nothing.

Run it from your project root (the folder with cli.py, main.py, proposal.py ...):

    python scan_project.py

It writes ONE file, project_scan.json (plus project_scan.txt, the same in readable form).
Send me project_scan.txt (or .json). I use it to build the reorganize script.

It records:
  * the folder/file tree (virtual env, caches, job outputs and storage are summarised, not listed)
  * for every .py file: lines, size, hash, top-level imports AND imports inside functions,
    which of them are your own modules, and what names are imported from them
  * every place a file reads a path or file name (__file__, Path(...), "data/...", "*.json", ".html", ".env")
  * environment variable names used (names only, NEVER values)
  * entry points (cli.py commands, FastAPI app, `if __name__ == "__main__"`)
  * non-Python files that mention your modules (README, .bat, .ps1, .env.example ...)
Secrets: .env values are never read into the report, only the key names.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path.cwd().resolve()

SKIP_DIRS = {"venv", ".venv", "env", ".git", "__pycache__", "node_modules", ".idea", ".vscode",
             ".mypy_cache", ".pytest_cache", "site-packages", ".ipynb_checkpoints"}
# folders whose contents are generated data: counted, not listed
SUMMARISE_DIRS = {"jobs", "qdrant", "qdrant_storage", "index", "outputs", "output", "logs"}
TEXT_EXT = {".py", ".md", ".txt", ".bat", ".ps1", ".sh", ".cfg", ".toml", ".ini", ".yaml", ".yml",
            ".json", ".html", ".js", ".css", ".example", ".csv"}
MAX_TEXT_BYTES = 2_000_000


def sha1(p: Path) -> str:
    h = hashlib.sha1()
    try:
        h.update(p.read_bytes())
    except Exception:
        return "unreadable"
    return h.hexdigest()[:12]


def rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def walk():
    """Return (files, summarised) - files are listed, summarised dirs are counted."""
    files, summ = [], {}
    for dp, dn, fn in os.walk(ROOT):
        dpp = Path(dp)
        keep = []
        for d in sorted(dn):
            if d in SKIP_DIRS or d.endswith(".egg-info"):
                summ[rel(dpp / d)] = {"skipped": "tooling / cache"}
                continue
            if d.lower() in SUMMARISE_DIRS:
                n = sum(len(f) for _, _, f in os.walk(dpp / d))
                summ[rel(dpp / d)] = {"files": n, "note": "generated data, not listed"}
                continue
            keep.append(d)
        dn[:] = keep
        for f in sorted(fn):
            if f.endswith(".pyc"):
                continue
            files.append(dpp / f)
    return files, summ


def read_text(p: Path) -> str:
    try:
        if p.stat().st_size > MAX_TEXT_BYTES:
            return ""
        return p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


PATH_HINT = re.compile(
    r"""(__file__|Path\(|\.json|\.html|\.yaml|\.yml|\.csv|\.jsonl|\.pkl|\.docx|\.env|\.txt|"""
    r"""data[/\\]|jobs[/\\]|knowledge_base|frontend|proposal_structure|ROOT|dir\b|_dir\b)"""
)
ENV_CALL = re.compile(r"""(?:_env|getenv|environ\.get|environ\[)\(?\s*["']([A-Z][A-Z0-9_]+)["']""")


def analyse_py(p: Path, local_mods: set[str]) -> dict:
    src = read_text(p)
    info = {"lines": src.count("\n") + 1, "bytes": len(src.encode("utf-8", "replace")),
            "sha1": sha1(p), "imports": [], "local_imports": {}, "path_refs": [], "env_vars": [],
            "entry_points": [], "syntax_error": None, "string_mentions_of_modules": []}
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        info["syntax_error"] = f"{e.msg} (line {e.lineno})"
        return info

    # imports, with scope (top-level or inside a function = "lazy")
    def visit(node, scope):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(ch, f"in {ch.name}()")
                continue
            if isinstance(ch, ast.ClassDef):
                visit(ch, f"in class {ch.name}")
                continue
            if isinstance(ch, ast.Import):
                for a in ch.names:
                    info["imports"].append({"line": ch.lineno, "scope": scope, "kind": "import",
                                            "module": a.name, "as": a.asname})
            elif isinstance(ch, ast.ImportFrom):
                info["imports"].append({"line": ch.lineno, "scope": scope, "kind": "from",
                                        "module": ("." * ch.level) + (ch.module or ""),
                                        "names": [a.name for a in ch.names]})
            else:
                visit(ch, scope)
    visit(tree, "top")

    for im in info["imports"]:
        top = im["module"].lstrip(".").split(".")[0]
        if top in local_mods or im["module"].startswith("."):
            key = im["module"]
            d = info["local_imports"].setdefault(key, {"names": [], "lines": [], "lazy": False})
            d["names"] += im.get("names", []) or [f"(module){'' if not im.get('as') else ' as ' + im['as']}"]
            d["lines"].append(im["line"])
            if im["scope"] != "top":
                d["lazy"] = True

    # path / file references, line by line (cheap but effective)
    for i, line in enumerate(src.splitlines(), 1):
        s = line.strip()
        if s.startswith("#"):
            continue
        if PATH_HINT.search(line) and ('"' in line or "'" in line or "__file__" in line or "Path(" in line):
            info["path_refs"].append({"line": i, "code": s[:200]})
        for m in ENV_CALL.finditer(line):
            if m.group(1) not in info["env_vars"]:
                info["env_vars"].append(m.group(1))
        if "__name__" in line and "__main__" in line:
            info["entry_points"].append(f"line {i}: if __name__ == '__main__'")
        if re.search(r"\bFastAPI\(", line):
            info["entry_points"].append(f"line {i}: FastAPI app")
        if re.search(r"argparse\.ArgumentParser|add_subparsers", line):
            info["entry_points"].append(f"line {i}: argparse CLI")
        if re.search(r"uvicorn", line):
            info["entry_points"].append(f"line {i}: mentions uvicorn")
        # module names inside strings, e.g. "main:app", "python cli.py"
        for mod in local_mods:
            if re.search(rf"""["'`][^"'`]*\b{re.escape(mod)}(\.py|:\w+)""", line):
                info["string_mentions_of_modules"].append({"line": i, "module": mod, "code": s[:160]})
    info["path_refs"] = info["path_refs"][:80]
    info["string_mentions_of_modules"] = info["string_mentions_of_modules"][:40]
    # public names defined (helps me spot who imports what)
    info["defines"] = [n.name for n in tree.body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))][:120]
    return info


def main():
    if not any((ROOT / n).exists() for n in ("cli.py", "main.py", "proposal.py")):
        print(f"WARNING: {ROOT} does not look like the project root (no cli.py / main.py / proposal.py).")
        print("cd into the folder that contains them and run again.")
    files, summarised = walk()
    py = [f for f in files if f.suffix == ".py"]
    local_mods = {f.stem for f in py if f.parent == ROOT}
    # also sub-packages (folders holding .py)
    for f in py:
        if f.parent != ROOT:
            local_mods.add(f.parent.relative_to(ROOT).parts[0])

    report = {
        "root_name": ROOT.name,
        "python": sys.version.split()[0],
        "tree": [], "summarised_dirs": summarised,
        "python_files": {}, "reverse_imports": {}, "non_python_mentions": {},
        "env_file_keys": [], "env_example_keys": [], "requirements": [], "notes": [],
    }

    for f in files:
        report["tree"].append({"path": rel(f), "bytes": f.stat().st_size})

    for f in py:
        report["python_files"][rel(f)] = analyse_py(f, local_mods)

    # who imports whom
    for path, info in report["python_files"].items():
        for mod, d in info["local_imports"].items():
            target = mod.lstrip(".").split(".")[0]
            report["reverse_imports"].setdefault(target, []).append(
                {"by": path, "names": sorted(set(d["names"])), "lazy": d["lazy"]})

    # non-python files that mention a local module or py file name
    for f in files:
        if f.suffix == ".py" or f.suffix.lower() not in TEXT_EXT or f.name == ".env":
            continue
        if f.name.startswith("project_scan"):
            continue
        txt = read_text(f)
        hits = []
        for m in sorted(local_mods):
            for mm in re.finditer(rf"\b{re.escape(m)}(\.py\b|:app\b)", txt):
                line_no = txt.count("\n", 0, mm.start()) + 1
                hits.append({"line": line_no, "text": mm.group(0)})
        if hits:
            report["non_python_mentions"][rel(f)] = hits[:30]

    # .env: KEY NAMES ONLY
    for name, key in ((".env", "env_file_keys"), (".env.example", "env_example_keys")):
        p = ROOT / name
        if p.exists():
            for line in read_text(p).splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    report[key].append(line.split("=", 1)[0].strip())
    rq = ROOT / "requirements.txt"
    if rq.exists():
        report["requirements"] = [l.strip() for l in read_text(rq).splitlines() if l.strip()][:60]

    # simple import-cycle check on the local graph (module level + lazy separately)
    graph = {}
    for path, info in report["python_files"].items():
        stem = Path(path).stem
        graph[stem] = {m.lstrip(".").split(".")[0] for m, d in info["local_imports"].items() if not d["lazy"]}
    cycles = []

    def dfs(n, stack, seen):
        if n in stack:
            cycles.append(stack[stack.index(n):] + [n])
            return
        if n in seen:
            return
        seen.add(n)
        for m in graph.get(n, ()):
            dfs(m, stack + [n], seen)
    seen = set()
    for n in graph:
        dfs(n, [], seen)
    report["import_cycles_top_level"] = [" -> ".join(c) for c in cycles[:10]]

    for path, info in report["python_files"].items():
        if info["syntax_error"]:
            report["notes"].append(f"{path}: syntax error {info['syntax_error']}")

    (ROOT / "project_scan.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (ROOT / "project_scan.txt").write_text(render_text(report), encoding="utf-8")
    print(f"Scanned {len(files)} files ({len(py)} python) in {ROOT}")
    print("Wrote project_scan.txt and project_scan.json  -> send me project_scan.txt")
    print("(nothing in your project was changed; .env values were not read)")


def render_text(r: dict) -> str:
    o = []
    w = o.append
    w(f"PROJECT SCAN  root folder name: {r['root_name']}   python {r['python']}")
    w("")
    w("== FILE TREE ==")
    for t in r["tree"]:
        w(f"  {t['path']}   ({t['bytes']:,} bytes)")
    for d, v in r["summarised_dirs"].items():
        w(f"  {d}/   [{', '.join(f'{k}={x}' for k, x in v.items())}]")
    w("")
    w("== PYTHON FILES ==")
    for path, i in r["python_files"].items():
        w(f"\n--- {path}  ({i['lines']} lines, sha1 {i['sha1']})")
        if i["syntax_error"]:
            w(f"    SYNTAX ERROR: {i['syntax_error']}")
        if i["entry_points"]:
            w("    entry points: " + "; ".join(i["entry_points"]))
        if i["local_imports"]:
            w("    imports from your own modules:")
            for m, d in i["local_imports"].items():
                names = ", ".join(sorted(set(d["names"])))
                w(f"      {m}: {names}   [lines {','.join(map(str, d['lines']))}{' LAZY(inside function)' if d['lazy'] else ''}]")
        ext = sorted({x['module'].split('.')[0] for x in i["imports"]
                      if x['module'].lstrip('.').split('.')[0] not in
                      {Path(p).stem for p in r['python_files']} and not x['module'].startswith('.')})
        if ext:
            w("    third-party/stdlib: " + ", ".join(ext))
        if i["env_vars"]:
            w("    env vars read: " + ", ".join(i["env_vars"]))
        if i["string_mentions_of_modules"]:
            w("    module names inside strings:")
            for s in i["string_mentions_of_modules"]:
                w(f"      line {s['line']}: {s['code']}")
        if i["path_refs"]:
            w("    path / file references:")
            for s in i["path_refs"]:
                w(f"      line {s['line']}: {s['code']}")
    w("")
    w("== WHO IMPORTS WHOM (reverse) ==")
    for m, lst in sorted(r["reverse_imports"].items()):
        w(f"  {m}  <-  " + "; ".join(f"{x['by']}({','.join(x['names'])}){' lazy' if x['lazy'] else ''}" for x in lst))
    w("")
    w("== TOP-LEVEL IMPORT CYCLES ==")
    w("  " + ("; ".join(r["import_cycles_top_level"]) or "none"))
    w("")
    w("== NON-PYTHON FILES MENTIONING YOUR MODULES ==")
    for f, h in r["non_python_mentions"].items():
        w(f"  {f}: " + ", ".join(f"{x['text']}@{x['line']}" for x in h))
    if not r["non_python_mentions"]:
        w("  none")
    w("")
    w(f"== .env KEYS (names only) ==\n  {', '.join(r['env_file_keys']) or '(no .env found)'}")
    w(f"== .env.example KEYS ==\n  {', '.join(r['env_example_keys']) or '(none)'}")
    w(f"== requirements.txt ==\n  {', '.join(r['requirements']) or '(none)'}")
    if r["notes"]:
        w("\n== NOTES ==")
        o.extend("  " + n for n in r["notes"])
    return "\n".join(o) + "\n"


if __name__ == "__main__":
    main()
