"""Step 5 — build the common backend input for each bug and configuration.

  python -m specrepair.backend STEPS12_DIR STEP3_DIR STEP4_DIR BUG [BUG ...] --output DIR

For every bug writes DIR/<bug>/<config>.json (and a .md copy of the prompt
section) for the configurations that add context to a backend:

- informal_plan_deps: the dependency context only; the backend appends it to
  its own informal plan;
- generated_specs:    Step 3 candidate specs (first round, unfiltered) + dependency context;
- filtered_specs:     Step 4 filtered specs (after all its rounds) + dependency context;
- diagnosed_specs:    the diagnosis-first specification section (specrepair.diagnose,
  `--diagnosed DIR` with <bug>/spec.md) + dependency context.

The structure holds method identities (signature, file, lines, declaration),
the spec of each method, the dependency context (selected methods, their
relations, the failing tests and where they fail), and the rendered prompt
section. A spec configuration without any spec is a fallback: the backend
uses its normal inputs and records it. Specs reach the backends only as
prompt text; nothing is executed. Ground-truth fault locations are never read.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from .backend_inputs import DIAGNOSED_SPECS, FILTERED_SPECS, GENERATED_SPECS, INFORMAL_PLAN_DEPS, SCHEMA
from .generate import dump
from .spec import clauses, load
from .tools import save

CONFIGS = (INFORMAL_PLAN_DEPS, GENERATED_SPECS, FILTERED_SPECS)
MAX_RELATIONS = 40
MAX_REASONS = 3
# Code of the related methods, most closely related first, within these limits (characters). Off by default: the
# dependency context gives each method's location only, and the agent reads the code it needs with its own tools.
MAX_CODE = int(os.environ.get("SPECREPAIR_DEP_CODE_CHARS", "0"))
MAX_CODE_PER_METHOD = 3000

SPEC_HEADER = """## Specifications of Related Methods

Specifications in the extended four-field format, generated from the project's documentation, comments, contracts
and failing tests{filtered}. They are evidence-based context, not proven correct, and they do not say where the bug
is. Use them to understand the intended behaviour; the repair is still validated by the tests.
- requires: what callers must ensure at method entry.
- pre-ghost: values captured at method entry; post-ghost: values computed after a normal return (`ret` is the
  return value).
- condition: what must hold after a normal return.
- ensures: further conditions after a normal return; `from-test` names the test assertion a clause restates.
- signals: the documented exception the method must throw when `when` holds at entry.
- internal-conditions: what must hold when execution reaches the anchored statement, on paths where `when` holds.
- checkable: false marks a condition quoted from documentation in natural language.
{status}"""
STATUS_NOTE = """Under each specification, "Test run" says how each clause fared when it was compiled into the current program and
the tests were run: violated by the failing test (it describes behaviour the failing test needs), held on the tests that
reached it, or not checked by any test (unverified: rely on it less). "unconfirmed" marks a clause the evidence review
could not establish but that held wherever the tests ran it.
"""
DIAGNOSED_HEADER = """## Specifications of Related Methods

Specifications derived by analysing the project's code, documentation, tests and test resources against the failing
test. "What the evidence shows" lists the facts and inconsistencies that bear on the failure; "Intended behaviour" is
the interpretation the evidence supports best; the code locations, class-level properties and method specifications
state that behaviour. They are evidence-based context, not proven correct; the repair is still validated by the tests.
- requires: what callers must ensure at method entry.
- condition / ensures: what must hold after a normal return (`ret` is the return value).
- signals: the exception the method must throw when `when` holds at entry.
- invariant (class level): what must hold for every object of the class.
- checkable: false marks a condition written in natural language.
Under each specification, "Test run" says whether the failing test violates a clause on the current program, by analysis.

"""


def dependency_context(context: dict) -> dict:
    """Selected methods, their relations and the failing tests (no ground truth)."""
    methods = [{"method": m["method"], "file": m["file"], "start_line": m.get("start_line"), "end_line": m.get("end_line"),
                "declaration": m.get("declaration"), "rank": m["selection"].get("rank"), "executed": m["selection"].get("executed"),
                "distance": m["selection"].get("distance"), "reasons": m["selection"].get("reasons", [])[:MAX_REASONS]}
               for m in sorted(context.get("methods", []), key=lambda m: m["selection"].get("rank") or 0)]
    selected = {m["method"] for m in methods}
    relations = [{"from": r["from"], "to": r["to"], "kind": r["kind"] + (" (" + r["observed"] + ")" if r.get("observed") else "")}
                 for r in context.get("relationships", [])
                 if r.get("from") in selected and r.get("to") in selected and r.get("from") != r.get("to")]
    relations = list({(r["from"], r["to"], r["kind"]): r for r in relations}.values())
    tests = []
    for test in context.get("tests", []):
        location = {k: v for k, v in (test.get("failure_location") or {}).items() if k != "note"}
        tests.append({"trigger": test["trigger"], "failure_location": location or None})
    # Implementations of the related methods (the code under repair: structure, not intended behaviour).
    evidence = {e["id"]: e for e in context.get("evidence", [])}
    code = {m["method"]: evidence.get((m.get("evidence") or {}).get("code"), {}).get("text", "") for m in context.get("methods", [])}
    budget = MAX_CODE
    for m in methods:
        text = code.get(m["method"], "")
        if text and budget > 0:
            shown = text[:min(MAX_CODE_PER_METHOD, budget)]
            m["code"] = shown + ("\n// ... truncated" if len(shown) < len(text) else "")
            budget -= len(shown)
    return {"methods": methods, "relationships": relations[:MAX_RELATIONS], "relationships_omitted": max(0, len(relations) - MAX_RELATIONS),
            "failing_tests": tests}


def render_dependencies(deps: dict) -> str:
    if not deps["methods"]:
        return ""
    lines = ["## Dependency Context", "",
             "Methods related to the failure by call, data and control dependencies (static analysis and failing-test "
             "coverage). The selection starts from where the failure is observed; it is not a fault localization.", ""]
    for test in deps["failing_tests"]:
        location = test.get("failure_location") or {}
        where = (" — failure observed in {} line {}".format(location.get("method"), location.get("line")) if location.get("method") else "")
        message = (": " + str(location.get("message"))[:300]) if location.get("message") else ""
        lines.append("Failing test: " + test["trigger"] + where + message)
    lines += ["", "Methods (most closely related first):"]
    for i, m in enumerate(deps["methods"], 1):
        span = "{}:{}-{}".format(m["file"], m["start_line"], m["end_line"]) if m.get("start_line") else m["file"]
        run = "executed by the failing test" if m.get("executed") else "not executed by the failing test"
        lines.append("{}. {} ({}; {}; distance {})".format(i, m["method"], span, run, m.get("distance")))
        if m.get("reasons"):
            lines.append("   why related: " + "; ".join(m["reasons"]))
    if deps["relationships"]:
        lines += ["", "Relations:"]
        lines += ["- {} -> {} ({})".format(r["from"], r["to"], r["kind"]) for r in deps["relationships"]]
        if deps.get("relationships_omitted"):
            lines.append("- ... {} more relations omitted".format(deps["relationships_omitted"]))
    with_code = [m for m in deps["methods"] if m.get("code")]
    if with_code:
        lines += ["", "Code of the related methods (the current, possibly buggy implementation):"]
        for m in with_code:
            lines += ["", "{} ({}:{})".format(m["method"], m["file"], m.get("start_line")), "```java", m["code"].rstrip(), "```"]
    return "\n".join(lines) + "\n"


def status_line(cid: str, status: dict) -> str:
    """One clause's test-run status in words."""
    outcome = status.get("runtime", "not_run")
    if outcome == "exposes":
        text = "violated by the failing test " + ", ".join(status.get("violated_by", [])[:2]) + " (behaviour the failing test needs)"
    elif outcome == "holds":
        text = "held on " + str(status.get("tests", 0)) + " tests"
    elif status.get("from_test"):
        text = "states what the test assertion " + status["from_test"] + " requires (written in words, not run)"
    else:
        text = "not checked by any test (unverified" + (": " + status["reason"] if status.get("reason") else "") + ")"
    if status.get("aborted_by"):
        text += "; on the failing test " + status["aborted_by"][0] + " the method threw before this could be checked"
    return "- " + cid + ": " + text + ("; unconfirmed by the evidence review" if status.get("unconfirmed") else "")


def render_specs(specs: list[dict], deps: dict, filtered: bool, statuses: dict | None = None) -> str:
    """Spec section: one YAML block per method, in dependency order, with the test-run status of each clause."""
    order = {m["method"]: i for i, m in enumerate(deps["methods"])}
    parts = [SPEC_HEADER.format(filtered=" and checked against that evidence" if filtered else "", status=STATUS_NOTE if statuses else "")]
    for spec in sorted(specs, key=lambda s: order.get(s["method"], len(order))):
        parts.append("### " + spec["method"] + "\n```yaml\n" + dump([spec]).strip() + "\n```\n")
        known = (statuses or {}).get(spec["method"]) or {}
        lines = [status_line(cid, known[cid]) for cid, _, _ in clauses(spec) if cid in known]
        if lines:
            parts.append("Test run:\n" + "\n".join(lines) + "\n")
    return "\n".join(parts)


def with_clauses(specs: list[dict]) -> list[dict]:
    return [s for s in specs if "insufficient_evidence" not in s and clauses(s)]


def build(context: dict, specs: list[dict], config: str, fallback_reason: str | None = None, sources: dict | None = None,
          statuses: dict | None = None, diagnosed: str | None = None) -> dict:
    deps = dependency_context(context)
    dependencies = render_dependencies(deps)
    if config == INFORMAL_PLAN_DEPS:
        section, used = dependencies, []
    elif config == DIAGNOSED_SPECS:
        used = []
        if not (diagnosed or "").strip() and not fallback_reason:
            fallback_reason = "no diagnosed specification section"
        section = "" if fallback_reason else DIAGNOSED_HEADER + diagnosed.strip() + "\n\n" + dependencies
    else:
        used = with_clauses(specs)
        if not used and not fallback_reason:
            fallback_reason = "no method has a specification clause"
        section = "" if fallback_reason else render_specs(used, deps, config == FILTERED_SPECS, statuses) + "\n" + dependencies
    by_method = {s["method"]: s for s in used}
    methods = [{"method": m["method"], "file": m["file"], "start_line": m["start_line"], "end_line": m["end_line"],
                "declaration": m["declaration"], "spec": by_method.get(m["method"])} for m in deps["methods"]]
    methods += [{"method": s["method"], "spec": s} for s in used if s["method"] not in {m["method"] for m in deps["methods"]}]
    return {"schema": SCHEMA, "bug_id": context["bug_id"], "config": config,
            "fallback": bool(fallback_reason) and config != INFORMAL_PLAN_DEPS, "fallback_reason": fallback_reason if config != INFORMAL_PLAN_DEPS else None,
            "prompt_section": section, "methods": methods, "dependency_context": deps, "sources": sources or {},
            "stats": {"prompt_chars": len(section),
                      "methods_with_spec": len(re.findall(r"^### .*\(", diagnosed or "", re.M)) if config == DIAGNOSED_SPECS else len(used),
                      "clauses": len(re.findall(r"^\s*- (expr|exception):", diagnosed or "", re.M)) if config == DIAGNOSED_SPECS
                      else sum(len(clauses(s)) for s in used),
                      "selected_methods": len(deps["methods"]), "relations": len(deps["relationships"])},
            "note": "Prompt context only: specs are not executed and are not proven correct."}


def prepare(bug: str, steps12: Path, step3: Path, step4: Path, output: Path, diagnosed_dir: Path | None = None) -> dict:
    context_path = steps12 / bug / "context.json"
    context = json.loads(context_path.read_text())
    generated_path, filtered_path = step3 / bug / "specs.yaml", step4 / bug / "filtered-specs.yaml"
    generated = load(generated_path.read_text()) if generated_path.exists() else []
    filtered = load(filtered_path.read_text()) if filtered_path.exists() else []
    summary_path = step4 / bug / "summary.json"
    step4_summary = json.loads(summary_path.read_text()) if summary_path.exists() else None
    status_path = step4 / bug / "filtered-status.json"
    statuses = json.loads(status_path.read_text()) if status_path.exists() else None
    reasons = {
        GENERATED_SPECS: None if generated_path.exists() else "no Step 3 output",
        FILTERED_SPECS: None if filtered_path.exists() else "no Step 4 output",
    }
    if step4_summary and step4_summary.get("fallback"):
        reasons[FILTERED_SPECS] = "no clause survived Step 4 filtering"
    sources = {"context": str(context_path), "generated_specs": str(generated_path), "filtered_specs": str(filtered_path)}
    configs, diagnosed = CONFIGS, None
    if diagnosed_dir is not None:
        diagnosed_path = diagnosed_dir / bug / "spec.md"
        diagnosed = diagnosed_path.read_text(encoding="utf-8") if diagnosed_path.exists() else ""
        reasons[DIAGNOSED_SPECS] = None if diagnosed_path.exists() else "no diagnosis output"
        sources["diagnosed_specs"] = str(diagnosed_path)
        configs = CONFIGS + (DIAGNOSED_SPECS,)
    result = {"bug_id": bug}
    for config in configs:
        specs = generated if config == GENERATED_SPECS else filtered if config == FILTERED_SPECS else []
        data = build(context, specs, config, reasons.get(config), sources, statuses if config == FILTERED_SPECS else None,
                     diagnosed if config == DIAGNOSED_SPECS else None)
        save(output / bug / (config + ".json"), data)
        (output / bug / (config + ".md")).write_text(data["prompt_section"] or "(fallback: " + str(data["fallback_reason"]) + ")\n")
        result[config] = {"fallback": data["fallback"], **data["stats"]}
    save(output / bug / "summary.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Step 5: common backend input")
    parser.add_argument("steps12", type=Path, help="directory with <bug>/context.json")
    parser.add_argument("step3", type=Path, help="directory with <bug>/specs.yaml")
    parser.add_argument("step4", type=Path, help="directory with <bug>/filtered-specs.yaml")
    parser.add_argument("bugs", nargs="+")
    parser.add_argument("--output", type=Path, required=True, help="set SPECREPAIR_BACKEND_INPUTS to this directory for the backends")
    parser.add_argument("--diagnosed", type=Path, help="directory with <bug>/spec.md from specrepair.diagnose (adds diagnosed_specs)")
    args = parser.parse_args(argv)
    for bug in args.bugs:
        try:
            result = prepare(bug, args.steps12, args.step3, args.step4, args.output, args.diagnosed)
        except Exception as exc:
            result = {"bug_id": bug, "status": "FAILED", "error": str(exc)[:1000]}
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
