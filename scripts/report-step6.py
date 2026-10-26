"""Step 6 report: the effect of formal specs within each backend, in one format for both.

  report-step6.py STEP6_OUT [--specs SPECS_DIR]  -> STEP6_OUT/step6-report.json and step6-report.md

STEP6_OUT/manifest.tsv (written by run-step6.sh) lists backend, configuration
and experiment directory; each directory holds the backend's bug_results.jsonl
(same schema for RepairAgent and ReInFix). SPECS_DIR is the output of
run-steps345.sh (step3/, step4/, backend-inputs/) for generation and filtering
outcomes.

Each backend is compared only with itself, over the bugs of its `baseline`
(no-spec control) run. A spec configuration does not run bugs without a
formal spec (their repair would equal the control run), so for those bugs it
takes the baseline outcome; they are counted as `no_spec`. Recorded per
configuration: plausible fixes (a test-passing patch), no-spec bugs, spec
failures, injected prompt size, tokens and cost; per bug an outcome matrix;
and, as representative failures, the bugs whose outcome differs between the
control and a spec configuration.
"""
import argparse
import json
from pathlib import Path
from statistics import mean

CONFIGS = ("baseline", "informal_plan", "informal_plan_deps", "generated_specs", "filtered_specs")
SPEC_CONFIGS = ("generated_specs", "filtered_specs")
FIXED = "FIXED"
NO_SPEC = "NO_SPEC"
EXAMPLES = 10
PAIRS = (("baseline", "generated_specs"), ("baseline", "filtered_specs"), ("generated_specs", "filtered_specs"),
         ("baseline", "informal_plan"), ("informal_plan", "informal_plan_deps"))


def records(experiment: Path) -> dict:
    """Last record per bug in an experiment's bug_results.jsonl."""
    out = {}
    path = experiment / "bug_results.jsonl"
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out["{}-{}".format(r.get("project"), r.get("bug_index"))] = r
    return out


def effective(by_config: dict, bugs: list) -> dict:
    """config -> bug -> (record, no_spec): spec configurations take the baseline record for bugs without a spec."""
    baseline = by_config.get("baseline", {}).get("rows", {})
    out = {}
    for config, run in by_config.items():
        rows = {}
        for bug in bugs:
            row = run["rows"].get(bug)
            no_spec = config in SPEC_CONFIGS and (row is None or row.get("spec_failure_reason") == NO_SPEC)
            if no_spec:
                row = baseline.get(bug)
            if row is not None:
                rows[bug] = (row, no_spec)
        out[config] = rows
    return out


def summarize(rows: dict) -> dict:
    outcomes = {}
    for row, _ in rows.values():
        outcomes[row.get("outcome")] = outcomes.get(row.get("outcome"), 0) + 1
    own = [row for row, no_spec in rows.values() if not no_spec]
    chars = [r.get("spec_prompt_chars") for r in own if r.get("spec_prompt_chars") is not None]
    tokens = [r.get("prompt_tokens") or 0 for r in own]
    return {"bugs": len(rows), "plausible_fixes": outcomes.get(FIXED, 0), "outcomes": outcomes,
            "no_spec": sum(no_spec for _, no_spec in rows.values()), "runs": len(own),
            "spec_failed": sum(r.get("outcome") == "SPEC_FAILED" for r in own),
            "mean_injected_chars": round(mean(chars)) if chars else None,
            "mean_prompt_tokens": round(mean(tokens)) if tokens else None,
            "total_cost_usd": round(sum(r.get("cost_usd") or 0 for r in own), 4)}


def differences(rows: dict, experiments: dict, bugs: list) -> list:
    out = []
    for a, b in PAIRS:
        if a not in rows or b not in rows:
            continue
        for bug in bugs:
            ra, rb = rows[a].get(bug), rows[b].get(bug)
            if not ra or not rb or ra[1] or rb[1]:
                continue
            if (ra[0].get("outcome") == FIXED) != (rb[0].get("outcome") == FIXED):
                fixed, other = (a, b) if ra[0].get("outcome") == FIXED else (b, a)
                lost = rows[other][bug][0]
                out.append({"bug": bug, "fixed_by": fixed, "not_fixed_by": other, "outcome_there": lost.get("outcome"),
                            "reason_there": lost.get("repair_failure_reason") or lost.get("spec_failure_reason"),
                            "experiment_there": experiments[other]})
    return out


def specs_outcomes(specs: Path, bugs: list) -> dict:
    """Generation, filtering and backend-input numbers per bug and in total."""
    rows, total = [], {"methods": 0, "generated": 0, "insufficient_evidence": 0, "clauses_generated": 0,
                       "kept": 0, "rejected": 0, "unresolved": 0, "revised": 0, "bugs_without_filtered_spec": 0}
    read = lambda p: json.loads(p.read_text()) if p.exists() else None
    for bug in bugs:
        s3, s4 = read(specs / "step3" / bug / "summary.json"), read(specs / "step4" / bug / "summary.json")
        rows.append({"bug": bug, "step3": s3, "step4": s4, "backend_inputs": read(specs / "backend-inputs" / bug / "summary.json")})
        if s3:
            total["methods"] += s3.get("methods", 0)
            total["generated"] += s3["status"].get("GENERATED", 0)
            total["insufficient_evidence"] += s3["status"].get("INSUFFICIENT_EVIDENCE", 0)
            total["clauses_generated"] += s3.get("clauses", 0)
        if s4:
            for d in ("kept", "rejected", "unresolved"):
                total[d] += s4["decisions"].get(d, 0)
            total["revised"] += s4.get("revised", 0)
            total["bugs_without_filtered_spec"] += bool(s4.get("fallback"))
    return {"total": total, "bugs": rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("step6", type=Path)
    parser.add_argument("--specs", type=Path, help="output of run-steps345.sh")
    args = parser.parse_args()
    runs: dict = {}
    for line in (args.step6 / "manifest.tsv").read_text().splitlines():
        if line.strip():
            backend, config, experiment = line.split("\t")
            runs.setdefault(backend, {})[config] = {"experiment": experiment, "rows": records(Path(experiment))}
    report = {"note": "Plausible = passes the tests. Bugs without a formal spec take the baseline outcome in spec configurations.",
              "backends": {}}
    all_bugs = set()
    for backend, by_config in runs.items():
        reference = by_config.get("baseline") or next(iter(by_config.values()))
        bugs = sorted(reference["rows"])
        all_bugs |= set(bugs)
        rows = effective(by_config, bugs)
        experiments = {c: r["experiment"] for c, r in by_config.items()}
        matrix = {bug: {c: (rows[c][bug][0].get("outcome") + (" (no spec: baseline)" if rows[c][bug][1] else "")) if bug in rows[c] else None
                        for c in CONFIGS if c in rows} for bug in bugs}
        report["backends"][backend] = {
            "bugs": len(bugs),
            "configurations": {c: {"experiment": experiments[c], **summarize(rows[c])} for c in CONFIGS if c in rows},
            "matrix": matrix, "differences": differences(rows, experiments, bugs),
            "no_spec": {c: sorted(b for b, (_, no_spec) in rows[c].items() if no_spec) for c in SPEC_CONFIGS if c in rows}}
    if args.specs:
        report["generation_and_filtering"] = specs_outcomes(args.specs, sorted(all_bugs))
    (args.step6 / "step6-report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    (args.step6 / "step6-report.md").write_text(markdown(report))
    print(markdown(report))


def markdown(report: dict) -> str:
    lines = ["# Step 6 comparison", "", report["note"], ""]
    for backend, data in report["backends"].items():
        lines += ["## " + backend + " ({} bugs)".format(data["bugs"]), "",
                  "| Configuration | Plausible fixes | Runs | No spec (baseline used) | Spec failures | Mean injected chars | Mean prompt tokens | Cost (USD) |",
                  "|---|---|---|---|---|---|---|---|"]
        for config, s in data["configurations"].items():
            lines.append("| {} | {} / {} | {} | {} | {} | {} | {} | {} |".format(
                config, s["plausible_fixes"], s["bugs"], s["runs"], s["no_spec"], s["spec_failed"], s["mean_injected_chars"],
                s["mean_prompt_tokens"], s["total_cost_usd"]))
        lines += ["", "Outcome differences on bugs both configurations ran (first {}):".format(EXAMPLES)]
        lines += ["- {}: fixed by {}, not by {} ({}; {})".format(d["bug"], d["fixed_by"], d["not_fixed_by"], d["outcome_there"],
                                                             (d["reason_there"] or "")[:120]) for d in data["differences"][:EXAMPLES]] or ["- none"]
        lines.append("")
    if "generation_and_filtering" in report:
        t = report["generation_and_filtering"]["total"]
        lines += ["## Generation and filtering", "",
                  "Methods {methods}: generated {generated}, insufficient evidence {insufficient_evidence}; clauses generated "
                  "{clauses_generated}: kept {kept}, rejected {rejected}, unresolved {unresolved} (revised {revised}); bugs with no "
                  "clause kept: {bugs_without_filtered_spec}.".format(**t), ""]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
