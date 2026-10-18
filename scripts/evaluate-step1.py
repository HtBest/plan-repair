"""Evaluate Step 1 selections against Defects4J ground truth (evaluation only).

  evaluate-step1.py OUT_DIR  -> OUT_DIR/step1-evaluation.json

For each bug: is a method containing a ground-truth buggy line selected, at
what rank, and was it executed? Ground truth is read here and nowhere in the
pipeline.
"""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from specrepair.source import SourceIndex
from specrepair.tools import WORK, save

out = Path(sys.argv[1])
rows = []
for summary in sorted(out.glob("*/summary.json")):
    bug = summary.parent.name
    data = json.loads(summary.read_text())
    row = {"bug_id": bug, "status": data.get("status"), "selected": data.get("selected"), "error": data.get("error")}
    methods = summary.parent / "methods.json"
    truth_file = WORK / "defects4j/buggy-lines" / (bug + ".buggy.lines")
    if not truth_file.exists():
        truth_file = Path(__file__).resolve().parents[1] / "data/buggy-lines" / (bug + ".buggy.lines")
    if methods.exists() and truth_file.exists():
        selection = json.loads(methods.read_text())
        context = json.loads((summary.parent / "context.json").read_text()) if (summary.parent / "context.json").exists() else {}
        workspace = Path(context.get("source", {}).get("workspace", WORK / "workspace" / bug))
        roots = [str(workspace / r) for r in context.get("source", {}).get("roots", [])]
        index = SourceIndex(roots) if roots else None
        truth = set()
        outside = []
        for raw in truth_file.read_text().splitlines():
            parts = raw.split("#")
            if len(parts) < 2 or index is None:
                continue
            method = index.at(parts[0], int(parts[1]))
            (truth.add(method.signature) if method else outside.append(parts[0] + ":" + parts[1]))
        picked = {s["method"]: s for s in selection["selected"]}
        hits = sorted((picked[m]["rank"], m, picked[m]["executed"], picked[m]["distance"]) for m in truth if m in picked)
        ranked = [c["method"] for c in selection.get("candidates", {}).get("top", [])]
        positions = [ranked.index(m) + 1 for m in truth if m in ranked]
        row.update(candidate_rank=min(positions) if positions else None, candidates_total=selection.get("candidates", {}).get("total"))
        row.update(truth_methods=sorted(truth), truth_outside_methods=outside,
                   hit=bool(hits), best_rank=hits[0][0] if hits else None, hit_executed=hits[0][2] if hits else None,
                   hit_distance=hits[0][3] if hits else None,
                   tests=[{k: t.get(k) for k in ("trigger", "status", "error")} for t in selection["tests"]])
    rows.append(row)
summary = {"bugs": len(rows), "prepared": sum(r["status"] == "PASS" for r in rows),
           "truth_selected": sum(bool(r.get("hit")) for r in rows),
           "truth_in_top3": sum(bool(r.get("best_rank") and r["best_rank"] <= 3) for r in rows),
           "truth_in_candidates_top": {k: sum(bool(r.get("candidate_rank") and r["candidate_rank"] <= k) for r in rows) for k in (5, 12, 20, 30, 60)},
           "rows": rows, "note": "Ground truth used for evaluation only."}
save(out / "step1-evaluation.json", summary)
print(json.dumps({k: v for k, v in summary.items() if k != "rows"}))
for r in rows:
    print(r["bug_id"], r["status"], "hit" if r.get("hit") else "MISS", r.get("best_rank"), "cand", r.get("candidate_rank"), "/", r.get("candidates_total"), r.get("selected"), (r.get("error") or "")[:120])
