"""Command line: run Steps 1-2 for Defects4J bugs.

  python -m specrepair.cli prepare Csv-11 OUT [--workspace DIR] [--previous FILE]

Writes OUT/<bug>/methods.json (Step 1) and OUT/<bug>/context.json (Step 2).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

from .context import collect
from .defects4j import checkout
from .methods import Limits, identify
from .tools import WORK, save


def prepare(bug_id: str, output: Path, workspace: Path | None = None, previous: Path | None = None) -> dict:
    started = time.monotonic()
    directory = output / bug_id
    directory.mkdir(parents=True, exist_ok=True)
    co = checkout(bug_id, (workspace or WORK / "workspace" / bug_id).resolve())
    methods = identify(co, directory, Limits.from_env())
    context = collect(co, methods, directory, previous)
    summary = {"bug_id": bug_id, "status": methods["status"], "selected": len(methods["selected"]),
               "executed": sum(s["executed"] for s in methods["selected"]), "evidence_items": len(context["evidence"]),
               "tests": [{k: t.get(k) for k in ("trigger", "status", "error")} for t in methods["tests"]],
               "seconds": round(time.monotonic() - started)}
    save(directory / "summary.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("bugs", nargs="+")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--workspace", type=Path, help="checkout directory (single bug)")
    p.add_argument("--previous", type=Path, help="previous-system artifact JSON (single bug)")
    args = parser.parse_args(argv)
    for bug in args.bugs:
        try:
            result = prepare(bug, args.output, args.workspace, args.previous)
        except Exception as exc:
            result = {"bug_id": bug, "status": "FAILED", "error": str(exc)[:1500]}
            save(args.output / bug / "summary.json", result)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
