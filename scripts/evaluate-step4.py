"""Evaluate Step 4 filtered specs on the methods containing a buggy line (evaluation only).

  evaluate-step4.py STEPS12_DIR STEP4_DIR [STEP4_DIR ...]  -> STEP4_DIR/step4-evaluation.json each

Several STEP4_DIRs are independent samples (Steps 3-4 run again); one run per
method is too noisy to compare pipeline versions. Per bug and sample: is a
method containing a ground-truth buggy line among the specified methods, how
many of its clauses were kept, and does a kept clause expose the failure (the
runtime check found it violated on a failing test and never on a passing one)?
"Kept" alone also counts clauses like `ret != null`; "exposes" is the measure of
a clause about the bug. Ground truth is read here and nowhere in the pipeline.
"""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from specrepair.source import SourceIndex
from specrepair.tools import WORK, save


def truth_methods(bug: str, context: dict) -> set[str]:
    truth_file = WORK / "defects4j/buggy-lines" / (bug + ".buggy.lines")
    if not truth_file.exists():
        truth_file = Path(__file__).resolve().parents[1] / "data/buggy-lines" / (bug + ".buggy.lines")
    index = SourceIndex([str(Path(context["source"]["workspace"]) / r) for r in context["source"]["roots"]])
    truth = set()
    for raw in truth_file.read_text().splitlines() if truth_file.exists() else []:
        parts = raw.split("#")
        if len(parts) >= 2 and parts[1].isdigit():
            method = index.at(parts[0], int(parts[1]))
            if method is not None:
                truth.add(method.signature)
    return truth


def runtime_of(row: dict) -> str:
    det = (row.get("revision") or {}).get("deterministic") or row.get("deterministic") or {}
    return (det.get("runtime") or {}).get("outcome", "not_run")


def evaluate(step4: Path, steps12: Path, truths: dict) -> dict:
    rows = []
    for log_file in sorted(step4.glob("*/assessment-log.json")):
        bug = log_file.parent.name
        if bug not in truths:
            truths[bug] = truth_methods(bug, json.loads((steps12 / bug / "context.json").read_text()))
        log = json.loads(log_file.read_text())
        buggy = [m for m in log["methods"] if m["method"] in truths[bug]]
        methods = []
        for m in buggy:
            clauses = m.get("clauses", [])
            methods.append({"method": m["method"], "status": m["status"], "clauses": len(clauses),
                            "kept": sum(c["decision"] == "kept" for c in clauses),
                            "exposes": sum(c["decision"] == "kept" and runtime_of(c) == "exposes" for c in clauses),
                            "rows": [{"id": c["id"], "decision": c["decision"], "runtime": runtime_of(c), "reason": c["reason"][:200],
                                      "clause": c["clause"]} for c in clauses]})
        exposing = sum(c["decision"] == "kept" and runtime_of(c) == "exposes" for m in log["methods"] for c in m.get("clauses", []))
        rows.append({"bug_id": bug, "truth_methods": sorted(truths[bug]), "truth_assessed": bool(buggy),
                     "truth_kept": any(m["kept"] for m in methods), "truth_exposes": any(m["exposes"] for m in methods),
                     "exposing_clauses_any_method": exposing, "methods": methods})
    summary = {"bugs": len(rows), "truth_assessed": sum(r["truth_assessed"] for r in rows), "truth_kept": sum(r["truth_kept"] for r in rows),
               "truth_exposes": sum(r["truth_exposes"] for r in rows), "bugs_with_exposing_clause": sum(r["exposing_clauses_any_method"] > 0 for r in rows),
               "rows": rows, "note": "Ground truth used for evaluation only."}
    save(step4 / "step4-evaluation.json", summary)
    return summary


steps12 = Path(sys.argv[1])
truths: dict = {}
samples = [(Path(d), evaluate(Path(d), steps12, truths)) for d in sys.argv[2:]]
for directory, summary in samples:
    print(directory, json.dumps({k: v for k, v in summary.items() if k not in ("rows", "note")}))
bugs = sorted({r["bug_id"] for _, s in samples for r in s["rows"]})
print("\nper bug over %d sample(s): buggy method kept a clause / kept a clause that exposes the failure / any method exposes" % len(samples))
for bug in bugs:
    rows = [r for _, s in samples for r in s["rows"] if r["bug_id"] == bug]
    if not any(r["truth_assessed"] for r in rows):
        print(" ", bug, "buggy method not selected")
        continue
    print(" ", bug, "%d/%d  %d/%d  %d/%d" % (sum(r["truth_kept"] for r in rows), len(rows), sum(r["truth_exposes"] for r in rows), len(rows),
                                            sum(r["exposing_clauses_any_method"] > 0 for r in rows), len(rows)))
    for r in rows[:1]:
        for m in r["methods"]:
            for c in m["rows"]:
                print("     ", c["id"], c["decision"], c["runtime"], "|", c["reason"][:100])
