"""Step 4 — check and filter candidate specifications.

  python -m specrepair.assess STEPS12_DIR STEP3_DIR BUG [BUG ...] --output OUT

Reads a bug's `context.json` (Step 2) and `specs.yaml` / `evidence.yaml`
(Step 3), then for every clause:

1. deterministic checks (`check.py`): format, Java syntax, purity, pre/post
   state, obvious tautologies/contradictions, and scope/symbols/types by
   compiling the fragments in context with javac against the bug's compiled
   checkout (unknown when that context is missing); then the runtime check
   (`runtime.py`): the clauses that pass are compiled into the buggy program and
   the failing tests and the specified classes' tests run once. A clause violated
   on a passing test is rejected; one violated only on a failing test (and held
   somewhere) exposes the failure and is kept whatever the assessor says (the
   tests outrank documentation and inherited contracts there), except a requires
   (the failing test's call is legitimate input) and a signals clause on a test
   that expects a normal result: those are rejected. Clauses derived from test
   assertions (`from-test`) are not sent to the assessor: they are kept unless a
   check fails;
2. LLM assessment against the source evidence: evidence support, intended
   (not buggy) behaviour, pre/post-state usage, logical consistency,
   unsupported implementation requirements and the null-check distinction.
   Verdict supported / contradicted / insufficient_evidence with a short
   explanation and evidence references. The assessor may revise a clause
   narrowly; the verdict then refers to the revised clause;
3. final checks: revised clauses rerun the deterministic checks; supported
   clauses that pass the required checks are kept; a clause the assessor finds
   insufficiently supported but that held on every test that ran it is kept as
   unconfirmed; everything else is recorded as rejected or unresolved. Each kept
   clause's test-run status goes with it to Step 5 (filtered-status.json), so the
   backend can tell verified clauses from unverified ones;
4. later rounds (--rounds, default SPECREPAIR_ROUNDS=3; 1 = filter only):
   methods with rejected clauses are regenerated (the Step 3 prompt plus this
   step's reasons for the rejections) and only the new clauses go through
   1-3. Kept clauses are locked; a round is accepted for a method only if it
   keeps every locked clause and adds at least one, otherwise that method
   stops. Insufficient evidence is not retried. The feedback comes from these
   checks only. Step 3's output stays the first round.

Writes OUT/<bug>/filtered-specs.yaml, filtered-evidence.yaml (clause IDs are
renumbered; the log maps them back), assessment-log.json, summary.json and
rounds/round-N.json (each round's generation and assessment records).
When no clause survives, the summary says `fallback: true` and the backends use
their normal inputs. Kept clauses are evidence-checked context, not proven
correct. Ground-truth fault locations and fixes are never read.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

import yaml

from .check import Javac, check_spec, declared, names, overall, result, texts
from .generate import MODEL, ask, canonical, dump, evidence_item, evidence_text, generate_method
from .spec import DOCUMENTING_KINDS, SUPPORTING_KINDS, EXIT_FIELDS, checkable, clauses, evidence_problems, from_test, load, problems
from .tools import WORK, save

VERDICTS = ("supported", "contradicted", "insufficient_evidence")
ASPECTS = ("evidence_support", "intended_behaviour", "state_usage", "consistency", "implementation_requirement", "null_check")
EVALUATED_AT = {"requires": "method entry", "condition": "normal return (ret = return value)", "ensures": "normal return (ret = return value)",
                "internal-conditions": "the anchored statement", "signals": "method entry; the method must then throw"}
MAX_ATTEMPTS = 2
ROUNDS = int(os.environ.get("SPECREPAIR_ROUNDS", "3"))   # generation-check rounds; 1 = filter only
RUNTIME = os.environ.get("SPECREPAIR_RUNTIME", "1") != "0"   # run the tests with the clauses compiled in

SYSTEM = """You assess candidate specification clauses of one Java method for an automated program repair tool.
The program contains a bug. The method's implementation is the code under repair: structural context only, never an
authoritative description of correct behaviour. Judge every clause against the evidence given (documentation, comments,
overridden/interface contracts, related methods, failing tests). Do not use outside knowledge of how the bug was fixed.

Clause fields and where they are evaluated:
- requires: obligations on the caller at method entry. Supported only when evidence says callers must satisfy it.
- condition: must hold after a normal return; `ret` is the return value, pre-ghost variables hold entry values.
- signals: the method must end with that exception when `when` holds at entry. A requires that excludes the same input
  contradicts it.
- internal-conditions: must hold when execution reaches the anchored statement (before/after it) on paths where `when`
  holds; binds name values of anchor sub-expressions.
- checkable: false marks natural-language text taken from documentation; judge its meaning.

For each clause decide these aspects, each "ok", "problem" or "unclear" (null_check may be "not_applicable"):
- evidence_support: the cited or shown evidence states or clearly implies the clause.
- intended_behaviour: it describes intended behaviour, not what the buggy code happens to do; a failing test's expectation
  counts, but one test value must not be generalized without supporting evidence. A clause restricted to the failing test's
  inputs that states what the test requires is supported by that test.
- state_usage: entry clauses use only the pre-state; post-state is read through ret, fields and post-ghosts; old values
  through pre-ghosts.
- consistency: consistent with the other clauses and with documented exceptions; not a tautology.
- faithfulness (part of evidence_support and intended_behaviour): the clause must not contradict any evidence shown,
  including the failing tests; an inherited contract does not apply where the tests show this method behaves otherwise
  (a method documented only with {@inheritDoc} has no documentation of its own); a general convention (e.g. "division by
  zero throws") is not evidence. In Java, == on objects is identity, and NaN is never == NaN.
- implementation_requirement: it does not demand a particular implementation (data structure, call order, caching, an
  internal check) that the evidence does not require.
- null_check: "x != null" at a dereference or in requires is a safety condition, not a statement of correct behaviour.
  It is supported only when evidence says the value cannot be null there or callers must not pass null. If evidence says
  the value may be null and documents what must happen (default result, exception), a non-null requirement is
  contradicted: the behaviour belongs in condition or signals. If nothing documents what must happen, it is
  insufficient_evidence. A comment like "x may be null" describes a possible state, not a requirement.

Verdict per clause:
- supported: every aspect ok (or not_applicable).
- contradicted: the evidence conflicts with the clause, it codifies the buggy behaviour, or it puts the behaviour in the
  wrong place (e.g. requires excluding an input that must throw, non-null requirement where null has documented handling).
- insufficient_evidence: plausible but not established by the evidence.
Deterministic check results are shown per clause. A clause that failed them (e.g. a symbol that does not exist) is
dropped unless you revise it.

Revision: only when a narrow change of the same clause makes it supported (weaken an over-general claim, use the right
field/method name, read old values through a pre-ghost that exists, cite the right evidence). Keep the same field; never
add claims the evidence does not support. The verdict, aspects and explanation then refer to the revised clause.
Revision formats: requires/condition {"expr": "...", "checkable": true}; signals {"exception": "...", "when": "...",
"checkable": true}; internal-conditions {"location": {...}, "binds": {}, "when": "...", "condition": "...",
"checkable": true}; each with "evidence": [ids].

Answer with one JSON object:
{"clauses": [{"id": "<clause id as given>", "verdict": "supported|contradicted|insufficient_evidence",
              "aspects": {"evidence_support": "...", "intended_behaviour": "...", "state_usage": "...", "consistency": "...",
                          "implementation_requirement": "...", "null_check": "..."},
              "explanation": "one or two sentences", "evidence": ["<evidence id>", ...], "revision": null}]}
Evidence ids must be copied exactly from the [id] labels in the input."""


# --- prompt ------------------------------------------------------------------------

def _summary(det: dict) -> str:
    if not det:
        return "not run"
    lines = [det["status"]]
    for name, r in det["checks"].items():
        if r["status"] in ("fail", "unknown"):
            lines.append(name + " " + r["status"] + ": " + "; ".join(r["problems"])[:600])
    lines += ["warning: " + w for w in det.get("warnings", [])]
    if det.get("runtime"):
        lines.append("runtime: " + describe(det["runtime"]))
    return "\n  ".join(lines)


def describe(runtime: dict) -> str:
    """One line on a clause's runtime outcome, for the assessor and the logs."""
    outcome = runtime.get("outcome")
    if outcome == "exposes":
        return ("violated on the failing test " + ", ".join(runtime["violated_failing"][:2]) + ", held in "
                + str(runtime["holds"]) + " evaluations on passing tests: it describes behaviour the failing test needs")
    if outcome == "never_held":
        return ("violated on the failing test " + ", ".join(runtime["violated_failing"][:2]) + " and never held on any test: "
                "it does not describe the program's behaviour anywhere")
    if outcome == "violated_passing":
        return "violated on the passing test " + ", ".join(runtime["violated_passing"][:2]) + ": it does not hold where the program works"
    if outcome == "holds":
        return "held in all " + str(runtime["holds"]) + " evaluations (" + str(runtime["tests"]) + " tests)"
    return outcome + (": " + runtime["reason"] if runtime.get("reason") else "")


def normal_result_tests(context: dict | None) -> set[str]:
    return {t["trigger"] for t in (context or {}).get("tests", []) if t.get("expects_exception") is False}


def aborted_by(runtime: dict, method: str, context: dict | None) -> list[str]:
    """Failing tests (expecting a normal result) that made `method` throw before an exit clause could be checked, where the
    test's failure output shows the exception coming out of this method."""
    found = []
    evidence = {e["id"]: e for e in (context or {}).get("evidence", [])}
    frame = "at " + method.split("(")[0].replace("$", ".") + "("
    for test in (context or {}).get("tests", []):
        if test["trigger"] not in runtime.get("aborted_failing", []) or test.get("expects_exception") is not False:
            continue
        trace = evidence.get(test.get("failure") or "", {}).get("text", "").replace("$", ".")
        if frame in trace:
            found.append(test["trigger"])
    return found


def runtime_conflict(field: str, runtime: dict, context: dict | None) -> str:
    """Why a clause the failing test reaches is wrong rather than exposing the failure ("" if it is not)."""
    if field == "signals":
        # Its `when` held on a failing test that expects a normal result, and the method threw: the clause makes the
        # failure (the exception) the required behaviour.
        held = [t for t in runtime.get("held_failing", []) if t in normal_result_tests(context)]
        if held:
            return ("the failing test " + held[0] + " expects a normal result for this input, so requiring an exception there "
                    "contradicts the test")
    if runtime.get("outcome") != "exposes":
        return ""
    if field == "requires":
        return ("the failing test " + runtime["violated_failing"][0] + " calls the method with inputs this requires excludes; the test's "
                "call is legitimate input, so the requirement on callers is wrong (state the expected result in condition or signals)")
    if field == "signals":
        hit = [t for t in runtime["violated_failing"] if t in normal_result_tests(context)]
        if hit:
            return ("the failing test " + hit[0] + " expects a normal result for this input, so requiring an exception there "
                    "contradicts the test")
    return ""


def attach_runtime(dets: list[dict | None], results: dict, specs: list[dict] | None = None, context: dict | None = None) -> None:
    """Record runtime outcomes as the `runtime` check of each clause: violated on a passing test fails it, and so does a
    requires (or a signals clause on a test expecting a normal result) that only the failing test violates."""
    for (i, cid), runtime in results.items():
        row = (dets[i] or {}).get("clauses", {}).get(cid)
        if row is None:
            continue
        row["runtime"] = runtime
        outcome = runtime["outcome"]
        field = next((f for c, f, _ in clauses(specs[i]) if c == cid), "") if specs else ""
        if field == "signals" and outcome == "never_held":
            # A signals clause is checked only on inputs where `when` holds; when only the failing test has such an input,
            # it cannot have held anywhere else. Violated there, it exposes the failure (rule (b) below still applies).
            runtime["outcome"] = outcome = "exposes"
        tests = row["checks"].get("tests") or {}
        if tests.get("status") == "fail" and outcome in ("holds", "exposes", "violated_passing"):
            # The first reading (it cites a failing test that expects a normal result) is decided by the run: that
            # test's input never met `when`, so the clause asks nothing of it (runtime_conflict catches the opposite).
            reached = set(runtime.get("held_failing", [])) | set(runtime.get("violated_failing", []))
            if not reached & normal_result_tests(context):
                row["checks"]["tests"] = result("pass", ["cites a failing test that expects a normal result, but the test run shows "
                                                         "that test's input does not meet the clause's condition"])
        aborted = aborted_by(runtime, specs[i]["method"] if specs else "", context)
        if aborted and field in EXIT_FIELDS:
            runtime["aborted_by"] = aborted
        conflict = runtime_conflict(field, runtime, context)
        if conflict:
            runtime["outcome"] = "contradicts_failing_test"
            row["checks"]["runtime"] = result("fail", [conflict])
        else:
            status = "fail" if outcome == "violated_passing" else "pass" if outcome in ("exposes", "holds") else "skipped"
            row["checks"]["runtime"] = result(status, [describe(runtime)])
        row["status"] = overall(row["checks"])


def prompt(context: dict, spec: dict, links: dict, det: dict, locked: frozenset = frozenset(), others: frozenset = frozenset(),
           implementation: bool = True) -> str:
    """The assessor's input. `locked`: kept in an earlier round; `others`: assessed in the other conversation.
    Both are shown as context only. `implementation=False` hides the method's own body (also when cited)."""
    method = next((m for m in context["methods"] if m["method"] == spec["method"]), None)
    text, shown = evidence_text(context, method, implementation) if method else ("TARGET METHOD: " + spec["method"] + " (not among the selected methods)\n\n", [])
    ev = {e["id"]: e for e in context["evidence"]}
    hidden = {own_code(context, spec["method"])} if not implementation else set()
    cited = dict.fromkeys(r for refs in links.values() for r in refs if r in ev and r not in shown and r not in hidden)
    text += "".join(evidence_item(ev[r], "Cited evidence", 3000) for r in cited)
    text += "SPECIFICATION UNDER ASSESSMENT (extended four-field format)\n" + dump([spec]) + "\n"
    for cid, field, clause in clauses(spec):
        if cid in locked or cid in others:
            why = "kept in an earlier round" if cid in locked else "assessed separately"
            text += ("CLAUSE " + cid + " (" + field + ", " + why + "; context only, do not assess)\n"
                     + (clause.rstrip() + "\n" if isinstance(clause, str) else dump(clause, many=False)) + "\n")
            continue
        text += ("CLAUSE " + cid + " (" + field + ", evaluated at " + EVALUATED_AT[field] + ")\n"
                 + (clause.rstrip() + "\n" if isinstance(clause, str) else dump(clause, many=False)) + "Cites: " + ", ".join(links.get(cid, [])) + "\n"
                 + "Deterministic checks: " + _summary(det["clauses"].get(cid, {})) + "\n\n")
    if det.get("notes"):
        text += "Spec-level notes: " + "; ".join(det["notes"]) + "\n\n"
    return text + "Assess every clause (" + ", ".join(cid for cid, _, _ in clauses(spec) if cid not in locked | others) + "). Answer with the JSON object only."


def own_code(context: dict, signature: str) -> str | None:
    """Evidence ID of a method's own implementation (the code under repair)."""
    method = next((m for m in context["methods"] if m["method"] == signature), None)
    return method["evidence"].get("code") if method else None


# --- answers -------------------------------------------------------------------------

def independent(item: dict, context: dict, own: str | None) -> bool:
    """Does a verdict cite evidence other than the method's own implementation?"""
    known = {e["id"] for e in context["evidence"]}
    return any(e in known and e != own for e in cited(item.get("evidence"), context))


def answer_problems(answer: Any, ids: list[str], context: dict | None = None, own: str | None = None) -> list[str]:
    """Problems of an assessor answer; with `context`, a contradicted verdict must cite independent evidence."""
    if not isinstance(answer, dict) or not isinstance(answer.get("clauses"), list):
        return ["answer must be an object with a list 'clauses'"]
    out, seen = [], set()
    for item in answer["clauses"]:
        if not isinstance(item, dict) or item.get("id") not in ids:
            out.append("unknown clause id " + repr(item.get("id") if isinstance(item, dict) else item))
            continue
        seen.add(item["id"])
        if item.get("verdict") not in VERDICTS:
            out.append(item["id"] + ": verdict must be one of " + ", ".join(VERDICTS))
        elif item["verdict"] == "contradicted" and context is not None and not independent(item, context, own):
            out.append(item["id"] + ": a contradicted verdict must cite the evidence that conflicts with the clause (documentation, a test, "
                       "a related method), not only the implementation under repair" + (" [" + own + "]" if own else "")
                       + ", which may be the bug; otherwise choose insufficient_evidence or supported")
        if item.get("revision") is not None and not isinstance(item["revision"], dict):
            out.append(item["id"] + ": revision must be null or an object")
        for value in (item.get("evidence"), (item.get("revision") or {}).get("evidence") if isinstance(item.get("revision"), dict) else None):
            if value is not None and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
                out.append(item["id"] + ": evidence must be a list of evidence ids")
    out += ["missing verdict for " + cid for cid in ids if cid not in seen]
    return out


TEXT_KEYS = {"requires": ("expr",), "condition": ("expr",), "ensures": ("expr",), "signals": ("when",), "internal-conditions": ("when", "condition")}


def is_revision(field: str, revision: Any) -> bool:
    """Does an answer's revision change the clause text? ({} or null means no revision.)"""
    return isinstance(revision, dict) and any(isinstance(revision.get(k), str) and revision[k].strip() for k in TEXT_KEYS[field])


def cited(value: Any, context: dict) -> list[str]:
    """Evidence IDs from an answer field (a list, or one ID as a string)."""
    values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return [canonical(v, context) for v in values if isinstance(v, str)]


def revised_body(field: str, original: Any, revision: dict) -> Any:
    """A revision in the generation answer format -> a clause body in the spec format."""
    body = {k: v for k, v in revision.items() if k not in ("evidence", "rationale")}
    if field in ("signals", "internal-conditions") and isinstance(original, dict):
        # Fields the revision leaves out keep their original values.
        body = {**original, **body}
    if body.get("checkable", True) is True:
        body.pop("checkable", None)
    if field == "internal-conditions":
        if not body.get("location") and isinstance(original, dict):
            body["location"] = original.get("location")
        if not body.get("binds"):
            body.pop("binds", None)
    if isinstance(original, dict) and original.get("id"):
        body["id"] = original["id"]
    if field in ("requires",) + EXIT_FIELDS and set(body) == {"expr"}:
        body = body["expr"]
    return body


def replace(spec: dict, cid: str, body: Any) -> dict:
    """A copy of `spec` with clause `cid` replaced in place (its positional ID stays)."""
    out = copy.deepcopy(spec)
    counts: dict[str, int] = {}
    for c, field, _ in clauses(spec):
        counts[field] = counts.get(field, 0) + 1
        if c != cid:
            continue
        if field == "condition":
            out["condition"] = body
        else:
            out[field][counts[field] - 1] = body
        return out
    raise KeyError(cid)


# --- per method -----------------------------------------------------------------------

def assess_method(context: dict, spec: dict, links: dict, det: dict, model: str, locked: frozenset = frozenset()) -> dict:
    """Assess one method spec (`locked` clauses are not assessed again).

    Entry/exit clauses (requires, condition, signals) are assessed without the method's
    implementation, so a verdict cannot rest on what the buggy code does; internal
    conditions need the code for their anchors and get their own conversation with it.
    """
    derived = frozenset(cid for cid, _, clause in clauses(spec) if from_test(clause))     # restate a test assertion: not assessed
    locked = locked | derived
    groups = [[cid for cid, field, _ in clauses(spec) if cid not in locked and (field == "internal-conditions") == internal] for internal in (False, True)]
    own = own_code(context, spec["method"])
    verdicts: dict[str, dict] = {}
    conversations = []
    for ids, internal in zip(groups, (False, True)):
        if ids:
            others = frozenset(cid for cid, _, _ in clauses(spec) if cid not in locked and cid not in ids)
            result = converse(context, spec, links, det, model, locked, others, internal, own)
            verdicts.update(result["verdicts"])
            conversations.append(result["log"])
    # A contradicted verdict that still rests only on the code under repair establishes nothing either way; one that
    # rests only on an inherited contract does not outweigh the failing test the clause rests on.
    inherited = {o["evidence"] for m in context["methods"] if m["method"] == spec["method"] for o in m.get("overrides", [])}
    from_tests = {e for t in context["tests"] for e in [t.get("failure"), t.get("source"), *t.get("assertions", []), *t.get("helpers", [])] if e}
    for cid, item in verdicts.items():
        if item["verdict"] != "contradicted":
            continue
        if not independent(item, context, own):
            item.update(verdict="insufficient_evidence", downgraded="contradicted without evidence other than the implementation under repair")
        elif set(cited(item.get("evidence"), context)) - {own} <= inherited and set(links.get(cid, [])) & from_tests:
            item.update(verdict="insufficient_evidence", downgraded="contradicted only by an inherited contract, while the clause rests on the failing test")
    log = {"model": model, "conversations": conversations,
           "prompt_sha256": ",".join(c["prompt_sha256"] for c in conversations), "prompt_chars": sum(c["prompt_chars"] for c in conversations),
           "attempts": [a for c in conversations for a in c["attempts"]]}
    return {"verdicts": verdicts, "log": log}


def converse(context: dict, spec: dict, links: dict, det: dict, model: str, locked: frozenset, others: frozenset,
             implementation: bool, own: str | None) -> dict:
    """One assessor conversation over the clauses not in `locked` or `others`."""
    ids = [cid for cid, _, _ in clauses(spec) if cid not in locked | others]
    user = prompt(context, spec, links, det, locked, others, implementation)
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
    log = {"implementation_shown": implementation, "prompt_sha256": hashlib.sha256(user.encode()).hexdigest(), "prompt_chars": len(user), "attempts": []}
    verdicts: dict[str, dict] = {}
    for _ in range(MAX_ATTEMPTS):
        started = time.monotonic()
        try:
            raw, usage = ask(messages, model)
        except Exception as exc:
            log["attempts"].append({"error": str(exc)[:500]})
            break
        record = {"usage": usage, "seconds": round(time.monotonic() - started, 1), "response": raw}
        try:
            answer = json.loads(raw)
            if isinstance(answer, dict) and isinstance(answer.get("clauses"), list):
                answer["clauses"] = [c for c in answer["clauses"] if not (isinstance(c, dict) and c.get("id") in locked | others)]
            found = answer_problems(answer, ids, context, own)
        except (ValueError, TypeError) as exc:
            answer, found = None, ["answer is not JSON: " + str(exc)[:200]]
        record["problems"] = found
        log["attempts"].append(record)
        if isinstance(answer, dict) and isinstance(answer.get("clauses"), list):
            for item in answer["clauses"]:
                if isinstance(item, dict) and item.get("id") in ids and item.get("verdict") in VERDICTS:
                    verdicts[item["id"]] = item
        if not found:
            break
        messages += [{"role": "assistant", "content": raw},
                     {"role": "user", "content": "The answer has problems:\n- " + "\n- ".join(found) + "\nReturn the complete corrected JSON object only."}]
    return {"verdicts": verdicts, "log": log}


def decide(det: dict, verdict: dict | None, require_typecheck: bool, derived_from: str = "", cites: list[str] | None = None) -> tuple[str, str]:
    """(kept | rejected | unresolved, reason) for one clause after assessment and final checks.
    `derived_from`: the test assertion a mechanically derived clause restates. `cites`: the clause's evidence; a supported
    clause no test ran is kept only if it cites documentation or a test (None: not checked)."""
    if det["status"] == "fail":
        failed = [name + ": " + "; ".join(r["problems"]) for name, r in det["checks"].items() if r["status"] == "fail"]
        return "rejected", "deterministic checks failed (" + " | ".join(failed)[:500] + ")"
    runtime = det.get("runtime") or {}
    if derived_from:
        return "kept", "restates the test assertion " + derived_from + ("" if runtime.get("outcome") in ("exposes", "holds") else
                                                                         " (not confirmed by a test run: " + str(runtime.get("outcome", "not run")) + ")")
    if runtime.get("outcome") == "exposes":
        # The failing test violates it and passing tests satisfy it: the tests outrank the assessor's reading of the evidence.
        return "kept", "exposes the failure (runtime)" + (" against the assessor's verdict " + verdict["verdict"]
                                                          if verdict and verdict["verdict"] != "supported" else "")
    if verdict is None:
        return "unresolved", "no assessor verdict"
    if verdict["verdict"] == "contradicted":
        return "rejected", "assessor: contradicted"
    if verdict["verdict"] == "insufficient_evidence" and runtime.get("outcome") == "holds" and runtime.get("holds_passing"):
        # Not established by the evidence, but true wherever the tests ran it, including passing tests (one that held only on
        # the failing test may describe the bug): kept, marked unconfirmed for the backend.
        return "kept", ("unconfirmed: assessor " + (verdict.get("downgraded") or "found the evidence insufficient") + "; held on "
                        + str(runtime["tests"]) + " tests")
    if verdict.get("downgraded"):
        return "unresolved", "assessor: " + verdict["downgraded"]
    if verdict["verdict"] == "insufficient_evidence":
        return "unresolved", "assessor: insufficient evidence"
    if det["status"] == "unknown" and require_typecheck:
        unknown = [name + ": " + "; ".join(r["problems"]) for name, r in det["checks"].items() if r["status"] == "unknown"]
        return "unresolved", "required checks undecided (" + " | ".join(unknown)[:500] + ")"
    if runtime.get("outcome") != "holds" and cites is not None and not any(str(r).split(":", 1)[0] in SUPPORTING_KINDS for r in cites):
        # No test ran it, so only the assessor's reading supports it: kept only when it rests on documentation or a test's code.
        return "unresolved", "not checked by any test and not stated by the documentation or a test (" + str(runtime.get("outcome", "not run")) + ")"
    return "kept", "supported" + (" (checks undecided: " + ", ".join(n for n, r in det["checks"].items() if r["status"] == "unknown") + ")"
                                  if det["status"] == "unknown" else "")


def clause_status(row: dict) -> dict:
    """How a kept clause was established, for the backend: test-run outcome, derived from a test, unconfirmed."""
    det = ((row.get("revision") or {}).get("deterministic") or row.get("deterministic") or {})
    runtime = det.get("runtime") or {}
    out = {"runtime": runtime.get("outcome", "not_run"), "tests": runtime.get("tests", 0)}
    if runtime.get("violated_failing"):
        out["violated_by"] = runtime["violated_failing"][:3]
    if runtime.get("reason"):
        out["reason"] = str(runtime["reason"])[:200]
    if from_test(row["clause"]):
        out["from_test"] = from_test(row["clause"])
    if runtime.get("aborted_by"):
        out["aborted_by"] = runtime["aborted_by"][:2]
    if str(row.get("reason", "")).startswith("unconfirmed"):
        out["unconfirmed"] = True
    return out


def assemble(spec: dict, kept: list[tuple[str, str, Any]], dropped_import: bool) -> dict:
    """The filtered spec: kept clauses (in their original order) and the ghosts they use."""
    out: dict = {"method": spec["method"]}
    used: set[str] = set()
    for _, field, body in kept:
        for _, text in texts(field, body):
            used |= names(text) if checkable(body) else set(text.replace(".", " ").split())
    post = spec.get("post-ghost") or ""
    keep_post = bool(post) and bool(declared(post) & used)
    pre = spec.get("pre-ghost") or ""
    keep_pre = bool(pre) and bool(declared(pre) & (used | (names(post, True) if keep_post else set())))
    if spec.get("import") and not dropped_import:
        out["import"] = spec["import"]
    for field in ("requires",):
        if any(f == field for _, f, _ in kept):
            out[field] = [b for _, f, b in kept if f == field]
    if keep_pre:
        out["pre-ghost"] = pre
    if keep_post:
        out["post-ghost"] = post
    for _, field, body in kept:
        if field == "condition":
            out["condition"] = body
    for field in ("ensures", "internal-conditions", "signals"):
        if any(f == field for _, f, _ in kept):
            out[field] = [b for _, f, b in kept if f == field]
    return out


def filter_method(context: dict, spec: dict, links: dict, javac: Javac | None, unavailable: str, model: str,
                  require_typecheck: bool, assessed: dict | None = None) -> dict:
    """Steps 4.1-4.3 for one method spec. `assessed` (tests) replaces the model call."""
    if "insufficient_evidence" in spec:
        return finish(context, spec, links, None, None, javac, unavailable, require_typecheck)
    det = check_spec(spec, links, context, javac, unavailable)
    assessed = assessed if assessed is not None else assess_method(context, spec, links, det, model)
    return finish(context, spec, links, det, assessed, javac, unavailable, require_typecheck)


def finish(context: dict, spec: dict, links: dict, det: dict | None, assessed: dict | None, javac: Javac | None, unavailable: str,
           require_typecheck: bool) -> dict:
    """Final checks and decisions for one method spec, given its deterministic results and assessment."""
    record: dict = {"method": spec["method"], "spec": spec, "evidence": links}
    if "insufficient_evidence" in spec or det is None or assessed is None:
        record.update(status="INSUFFICIENT_EVIDENCE", clauses=[], filtered=None)
        return record
    record["deterministic_notes"] = det["notes"]
    record["assessment"] = assessed.get("log")
    verdicts = assessed["verdicts"]
    # Final checks: revised clauses rerun the deterministic checks (all revisions of the method together).
    revised, revised_links = spec, dict(links)
    revisions = {}
    for cid, field, clause in clauses(spec):
        revision = (verdicts.get(cid) or {}).get("revision")
        exposes = ((det["clauses"].get(cid) or {}).get("runtime") or {}).get("outcome") == "exposes"
        if is_revision(field, revision) and not exposes:      # a revision would lose the runtime result
            try:
                body = revised_body(field, clause, revision)
                revised = replace(revised, cid, body)
            except (KeyError, TypeError, AttributeError, IndexError) as exc:
                revisions[cid] = {"error": "revision not applicable: " + str(exc)[:200]}
                continue
            revised_links[cid] = cited(revision.get("evidence"), context) or links.get(cid, [])
            revisions[cid] = {"clause": body, "evidence": revised_links[cid]}
    recheck = check_spec(revised, revised_links, context, javac, unavailable) if any("clause" in r for r in revisions.values()) else None
    if recheck:
        record["recheck_notes"] = recheck["notes"]
    final_spec = revised if recheck else spec
    final_notes = (recheck or det)["notes"]
    kept, rows = [], []
    for cid, field, clause in clauses(spec):
        final_clause = revisions[cid]["clause"] if "clause" in revisions.get(cid, {}) else clause
        verdict = verdicts.get(cid)
        row = {"id": cid, "field": field, "clause": clause, "evidence": links.get(cid, []),
               "deterministic": det["clauses"].get(cid), "assessment": None, "revision": None}
        if verdict is not None:
            row["assessment"] = {k: verdict.get(k) for k in ("verdict", "aspects", "explanation", "evidence")}
        current = det["clauses"].get(cid)
        if cid in revisions:
            row["revision"] = revisions[cid]
            if "error" not in revisions[cid]:
                current = recheck["clauses"].get(cid)
                row["revision"]["deterministic"] = current
        cites = list((revisions.get(cid) or {}).get("evidence") or links.get(cid) or []) + cited((verdict or {}).get("evidence"), context)
        decision, reason = decide(current, verdict, require_typecheck, from_test(final_clause), cites) if current else ("rejected", "not checked")
        if decision == "kept" and "error" in revisions.get(cid, {}):
            decision, reason = "unresolved", revisions[cid]["error"]
        row["decision"], row["reason"] = decision, reason
        if decision == "kept":
            kept.append((cid, field, final_clause))
        rows.append(row)
    record["clauses"] = rows
    if not kept:
        record.update(status="NO_CLAUSE_KEPT", filtered=None)
        return record
    filtered = assemble(final_spec, kept, any(n.startswith("import does not compile") for n in final_notes))
    renumbered = {old: new for (old, _, _), (new, _, _) in zip(kept, clauses(filtered))}
    filtered_links = {renumbered[cid]: revised_links.get(cid, []) for cid, _, _ in kept}
    for row in rows:
        row["filtered_id"] = renumbered.get(row["id"])
    status = {row["filtered_id"]: clause_status(row) for row in rows if row.get("filtered_id")}
    record.update(status="FILTERED", filtered=filtered, filtered_evidence=filtered_links, filtered_status=status,
                  filtered_problems=problems(filtered) + evidence_problems(filtered, filtered_links, context))
    return record


# --- later rounds ------------------------------------------------------------------------

FIELDS = ("requires", "condition", "ensures", "internal-conditions", "signals")


def rejected(record: dict) -> list[dict]:
    """Clause rows worth another round: failed checks or contradicted (insufficient evidence is not retried)."""
    return [row for row in record.get("clauses") or [] if row["decision"] == "rejected" and not from_test(row["clause"])]


def _declared(text: str) -> set[str]:
    try:
        return declared(text) if text else set()
    except Exception:
        return set()


def _show(clause: Any) -> str:
    return clause.strip() if isinstance(clause, str) else json.dumps(clause, ensure_ascii=False)


TAG = re.compile(r"@(throws|exception)\s+([\w.$]+)\s*([^@]*)|@return\s+([^@]*)", re.S)


def documented(context: dict, signature: str) -> list[tuple[str, str, str]]:
    """Documented items of a method: ("throws", exception simple name, text) and ("return", "", text). The method's own
    Javadoc, or its inherited contract's when it has none of its own (only {@inheritDoc})."""
    method = next((m for m in context.get("methods", []) if m["method"] == signature), None)
    if method is None:
        return []
    ev = {e["id"]: e for e in context.get("evidence", [])}
    own = ev.get(method["evidence"].get("doc") or "", {}).get("text", "")
    texts = [own] if re.sub(r"[/*\s]|\{@inheritDoc\}", "", own) else []
    if not texts or "{@inheritDoc}" in own:
        texts += [ev.get(o["evidence"], {}).get("text", "") for o in method.get("overrides", []) if str(o.get("evidence", "")).startswith("doc:")]
    items = []
    for text in texts:
        for kind, name, words, returned in TAG.findall(text):
            clean = lambda t: " ".join(t.replace("*", " ").split()).rstrip("/ ")[:200]
            items.append(("throws", name.split(".")[-1], clean(words)) if kind else ("return", "", clean(returned)))
    return list(dict.fromkeys(items))


def uncovered(context: dict, record: dict) -> list[str]:
    """Documented return values and exceptions that no kept clause states (derived test clauses cover single inputs only)."""
    kept = record.get("filtered") or {}
    exceptions = {str(c.get("exception", "")).split(".")[-1] for _, f, c in clauses(kept) if f == "signals" and isinstance(c, dict)}
    returns = any(f in EXIT_FIELDS and not from_test(c) for _, f, c in clauses(kept))
    out = []
    for kind, name, text in documented(context, record["method"]):
        if kind == "throws" and name not in exceptions:
            out.append("@throws " + name + " " + text)
        elif kind == "return" and text and not returns:
            out.append("@return " + text)
    return out


def feedback(record: dict, missing: list[str] | None = None) -> str:
    """This step's result for one method, added to the next round's generation prompt (no ground truth, no test runs).
    `missing`: documented behaviour no kept clause states yet."""
    kept = record.get("filtered") or {"method": record["method"]}
    parts = ["RESULT OF THE PREVIOUS ROUND (automatic checks and an evidence assessment of your earlier answer)\n"]
    if clauses(kept):
        parts.append("Kept clauses; they stay as they are, do not repeat them:\n" + dump([kept]))
        ghosts = sorted(_declared(kept.get("pre-ghost") or "") | _declared(kept.get("post-ghost") or ""))
        if ghosts:
            parts.append("Ghost variables already declared (use them, do not declare them again): " + ", ".join(ghosts) + "\n")
        if kept.get("condition") not in (None, "", {}):
            parts.append("A condition is already kept: leave condition empty.\n")
    else:
        parts.append("No clause was kept.\n")
    if missing:
        parts.append("Documented behaviour that no kept clause states yet; cover each one faithfully (with checkable: false and "
                     "the documentation's words where it cannot be written in Java), or leave it out if you cannot state it "
                     "without contradicting the evidence:\n" + "".join("- " + m + "\n" for m in missing))
    if rejected(record):
        parts.append("Rejected clauses:\n")
    for row in rejected(record):
        judged = (row.get("revision") or {}).get("clause", row["clause"])
        assessment = row.get("assessment") or {}
        aspects = [k for k, v in (assessment.get("aspects") or {}).items() if v == "problem"]
        hint = ("\n  hint: a passing test violates it, so it does not hold for every input: restrict it to the inputs the "
                "evidence speaks about (a missing precondition, e.g. `!(guard) || ...`) or correct the stated behaviour"
                if "violated on the passing test" in row["reason"] else "")
        parts.append("- " + row["field"] + ": " + _show(judged) + "\n  reason: " + row["reason"] + hint
                     + ("\n  assessor: " + str(assessment["explanation"])[:600] if assessment.get("explanation") else "")
                     + ("\n  aspects with problems: " + ", ".join(aspects) if aspects else "") + "\n")
    parts.append("Write replacement clauses only where the evidence supports a corrected clause and leave the other fields "
                 "empty; answer insufficient_evidence if no replacement is supported. Do not weaken a clause into a trivial "
                 "or uninformative one just to pass the checks.\n\n")
    return "".join(parts)


def merge(base: dict, base_links: dict, new: dict, new_links: dict) -> tuple[dict, dict, frozenset, list[str]]:
    """Kept clauses (first in each field, so their IDs stay) plus a new round's clauses -> (spec, links, locked IDs, notes)."""
    out: dict = {"method": base["method"]}
    notes: list[str] = []
    if "insufficient_evidence" in new:
        new = {"method": new["method"]}
    lines = [line for line in (base.get("import") or "").splitlines() if line.strip()]
    lines += [line for line in (new.get("import") or "").splitlines() if line.strip() and line.strip() not in {x.strip() for x in lines}]
    if lines:
        out["import"] = "\n".join(lines)
    taken = _declared(base.get("pre-ghost") or "") | _declared(base.get("post-ghost") or "")
    for ghost in ("pre-ghost", "post-ghost"):
        added = []
        for statement in (s.strip() + ";" for s in (new.get(ghost) or "").split(";") if s.strip()):
            names_ = _declared(statement)
            if names_ & taken:
                notes.append("new " + ghost + " dropped, already declared: " + statement)
                continue
            taken |= names_
            added.append(statement)
        text = "\n".join(t for t in [(base.get(ghost) or "").strip()] + added if t)
        if text:
            out[ghost] = text
    entries = []
    for field in FIELDS:
        for source, source_links, is_base in ((base, base_links, True), (new, new_links, False)):
            for cid, f, clause in clauses(source):
                if f != field:
                    continue
                if field == "condition" and any(e[0] == "condition" for e in entries):
                    notes.append("new condition dropped: a condition is already kept")
                    continue
                entries.append((field, clause, source_links.get(cid) or [], is_base))
    for field, clause, _, _ in entries:
        if field == "condition":
            out["condition"] = clause
        else:
            out.setdefault(field, []).append(clause)
    links, locked = {}, set()
    for (cid, _, _), (_, _, refs, is_base) in zip(clauses(out), entries):
        links[cid] = list(refs)
        if is_base:
            locked.add(cid)
    return out, links, frozenset(locked), notes


# --- final consistency check -------------------------------------------------------------

CONSISTENCY = """You check the final specification of one Java method, whose clauses were kept one by one, as a whole.
Find clauses that contradict each other (no behaviour can satisfy both, or they demand different results for the same
input) or contradict the evidence shown (documentation, inherited contracts where the tests do not override them, the
failing tests). A clause marked from-test restates a test assertion and is authoritative; never drop it.
Report only real contradictions, each with the evidence that shows which clause is wrong. Answer with one JSON object:
{"conflicts": [{"ids": ["<clause id>", ...], "drop": "<the clause id that is wrong>", "explanation": "one sentence",
                "evidence": ["<evidence id>", ...]}]}
and {"conflicts": []} when there are none. Evidence ids must be copied exactly from the [id] labels in the input."""


CONFIRM = """A reviewer claims that a clause of a Java method's specification is wrong because it contradicts other clauses or
the evidence. Check the claim. It holds only if you can give a concrete situation (inputs and object state) in which the
clause demands something that the other clause or the cited evidence rules out. Read Java conditions exactly: a clause with
a condition (`when`, a guard `!a || b`, a ternary) demands nothing outside it. Answer with one JSON object:
{"confirmed": true or false, "situation": "<the concrete situation, or why there is none>"}"""


def confirm_conflict(context: dict, spec: dict, links: dict, item: dict, victim: str, model: str) -> tuple[bool, dict]:
    """A second, separate request: does the claimed contradiction hold for a concrete situation?"""
    ev = {e["id"]: e for e in context["evidence"]}
    shown = dict.fromkeys(r for r in list(item.get("evidence") or []) + list(links.get(victim, [])) if r in ev)
    text = "".join(evidence_item(ev[r], "Evidence", 3000) for r in shown)
    text += ("SPECIFICATION\n" + dump([spec]) + "\nCLAIM: clause " + victim + " is wrong (conflicting clauses: "
             + ", ".join(str(i) for i in item.get("ids") or []) + "). " + str(item.get("explanation", ""))[:600]
             + "\n\nAnswer with the JSON object only.")
    try:
        raw, usage = ask([{"role": "system", "content": CONFIRM}, {"role": "user", "content": text}], model)
        answer = json.loads(raw)
    except Exception as exc:
        return False, {"error": str(exc)[:300]}
    return isinstance(answer, dict) and answer.get("confirmed") is True, {"usage": usage, "response": raw}


TEST_ONLY = ("test", "test-helper", "assertion", "failure")


def refuted_by_run(item: dict, victim: str, status: dict, context: dict) -> bool:
    """A contradiction with the tests alone, claimed for a clause the tests ran and that agreed with them: the run refutes it."""
    kinds = {str(e).split(":", 1)[0] for e in cited(item.get("evidence"), context)}
    return bool(kinds) and kinds <= set(TEST_ONLY) and (status.get(victim) or {}).get("runtime") in ("holds", "exposes")


def consistency(context: dict, record: dict, model: str) -> dict:
    """One assessor pass over a method's kept clauses together; drops the clauses it shows to be contradictory."""
    spec = record.get("filtered") or {}
    ids = [cid for cid, _, _ in clauses(spec)]
    if len(ids) < 2:
        return {"dropped": [], "log": None}
    method = next((m for m in context["methods"] if m["method"] == spec["method"]), None)
    text = evidence_text(context, method, False)[0] if method else ""
    status = record.get("filtered_status") or {}
    text += "FINAL SPECIFICATION\n" + dump([spec]) + "\nTest-run status per clause: " + json.dumps(status, ensure_ascii=False)[:3000]
    text += "\n\nList the contradictions. Answer with the JSON object only."
    messages = [{"role": "system", "content": CONSISTENCY}, {"role": "user", "content": text}]
    log = {"prompt_sha256": hashlib.sha256(text.encode()).hexdigest(), "prompt_chars": len(text), "attempts": []}
    own = own_code(context, spec["method"])
    derived = {cid for cid, _, c in clauses(spec) if from_test(c)}
    dropped: dict[str, str] = {}
    for _ in range(MAX_ATTEMPTS):
        try:
            raw, usage = ask(messages, model)
        except Exception as exc:
            log["attempts"].append({"error": str(exc)[:500]})
            break
        log["attempts"].append({"usage": usage, "response": raw})
        try:
            answer = json.loads(raw)
            conflicts = answer["conflicts"] if isinstance(answer, dict) and isinstance(answer.get("conflicts"), list) else None
        except ValueError:
            conflicts = None
        if conflicts is None:
            messages += [{"role": "assistant", "content": raw}, {"role": "user", "content": "Answer with the JSON object {\"conflicts\": [...]} only."}]
            continue
        for item in conflicts:
            if not isinstance(item, dict) or item.get("drop") not in ids or not independent(item, context, own):
                continue          # a drop must name a clause and cite evidence other than the code under repair
            victim = item["drop"]
            # The test assertion is authoritative: drop the other clauses of the conflict instead.
            victims = [i for i in item.get("ids") or [] if i in ids and i not in derived] if victim in derived else [victim]
            for v in victims:
                if v in dropped:
                    continue
                if refuted_by_run(item, v, status, context):
                    log.setdefault("refused", []).append({"id": v, "why": "the tests ran it and it agreed with them", "claim": item})
                    continue
                confirmed, check = confirm_conflict(context, spec, record.get("filtered_evidence") or {}, item, v, model)
                log.setdefault("confirmations", []).append({"id": v, "confirmed": confirmed, **check})
                if confirmed:
                    dropped[v] = str(item.get("explanation", ""))[:300]
        break
    if dropped:
        drop_clauses(record, dropped)
    return {"dropped": sorted(dropped), "log": log}


def drop_clauses(record: dict, reasons: dict[str, str]) -> None:
    """Reject kept clauses (by filtered ID) and rebuild the filtered spec, its evidence and status."""
    for row in record["clauses"]:
        if row.get("filtered_id") in reasons:
            row["decision"], row["reason"] = "rejected", "consistency: " + reasons[row["filtered_id"]]
    rows = [row for row in record["clauses"] if row["decision"] == "kept"]
    old, links, status = record["filtered"], record.get("filtered_evidence") or {}, record.get("filtered_status") or {}
    if not rows:
        record.update(status="NO_CLAUSE_KEPT", filtered=None, filtered_evidence=None, filtered_status=None)
        for row in record["clauses"]:
            row["filtered_id"] = None
        return
    body = {cid: c for cid, _, c in clauses(old)}
    kept = [(row["filtered_id"], row["field"], body[row["filtered_id"]]) for row in rows]
    filtered = assemble(old, kept, False)
    renumbered = {o: n for (o, _, _), (n, _, _) in zip(kept, clauses(filtered))}
    record.update(filtered=filtered, filtered_evidence={renumbered[o]: links.get(o, []) for o in renumbered},
                  filtered_status={renumbered[o]: status.get(o, {}) for o in renumbered})
    for row in record["clauses"]:
        row["filtered_id"] = renumbered.get(row.get("filtered_id"))


def locked_verdicts(record: dict) -> dict:
    """The verdicts of a record's kept clauses, under their IDs in the filtered spec (the next round's locked IDs)."""
    return {row["filtered_id"]: dict(row["assessment"] or {}, id=row["filtered_id"], revision=None)
            for row in record.get("clauses") or [] if row["decision"] == "kept" and row.get("filtered_id")}


def kept_count(record: dict) -> int:
    return sum(row["decision"] == "kept" for row in record.get("clauses") or [])


def improves(old: dict, new: dict) -> bool:
    """Accept a new round for a method only if it keeps every locked clause and adds at least one."""
    rows = new.get("clauses") or []
    return all(row["decision"] == "kept" for row in rows if row.get("locked")) and kept_count(new) > kept_count(old)


def only_tests_failed(row: dict) -> bool:
    """Failed only the first reading of the tests filter, which the test run decides (attach_runtime)."""
    return row["status"] == "fail" and [n for n, r in row["checks"].items() if r["status"] == "fail"] == ["tests"]


def run_round(context: dict, specs: list[dict], method_links: list[dict], javac: Javac | None, unavailable: str, model: str,
              parallel: int, require_typecheck: bool, locked: list[frozenset] | None = None,
              verdicts: list[dict] | None = None, runtime_dir: Path | None = None) -> list[dict]:
    """Steps 4.1-4.3 for a list of method specs; locked clauses are rechecked but not assessed again.
    With `runtime_dir`, the clauses that pass the deterministic checks also run with the tests (`runtime.py`)."""
    locked = locked or [frozenset()] * len(specs)
    verdicts = verdicts or [{}] * len(specs)
    # javac runs one at a time (sequential here and in finish); assessor requests run in parallel.
    dets = [None if "insufficient_evidence" in s else check_spec(s, l, context, javac, unavailable) for s, l in zip(specs, method_links)]
    if javac is not None and runtime_dir is not None and specs:
        from .runtime import check_runtime
        ready = [{cid for cid, r in d["clauses"].items() if r["status"] == "pass" or only_tests_failed(r)} if d else set() for d in dets]
        try:
            covering = {m["method"]: m["selection"].get("test_classes", []) for m in context.get("methods", [])}
            results, run = check_runtime(javac, specs, ready, runtime_dir, covering)
        except Exception as exc:          # a broken test run must not decide clauses
            results, run = {}, {"status": "failed", "reason": str(exc)[:1000]}
        attach_runtime(dets, results, specs, context)
        save(runtime_dir / "summary.json", run)
    with ThreadPoolExecutor(parallel) as pool:
        assessed = list(pool.map(lambda i: None if dets[i] is None else
                                 assess_method(context, specs[i], method_links[i], dets[i], model, locked[i]), range(len(specs))))
    for a, v in zip(assessed, verdicts):
        if a is not None:
            a["verdicts"].update(v)
    records = [finish(context, s, l, d, a, javac, unavailable, require_typecheck) for s, l, d, a in zip(specs, method_links, dets, assessed)]
    for record, ids in zip(records, locked):
        for row in record["clauses"]:
            row["locked"] = row["id"] in ids
    return records


def _usage(logs: list[dict]) -> dict:
    usage = [a.get("usage", {}) for log in logs for a in (log or {}).get("attempts") or []]
    return {"requests": len(usage), "prompt_tokens": sum(u.get("prompt_tokens", 0) for u in usage),
            "completion_tokens": sum(u.get("completion_tokens", 0) for u in usage)}


def _add(total: dict, part: dict) -> None:
    for key, value in part.items():
        total[key] = total.get(key, 0) + value


# --- per bug -------------------------------------------------------------------------------

def compiler(context: dict, bug: str, work: Path) -> tuple[Javac | None, str]:
    """javac over the bug's compiled checkout, or why it is unavailable."""
    from .defects4j import checkout
    from .source import SourceIndex, source_digest
    try:
        workspace = Path(context["source"]["workspace"])
        if not workspace.exists():
            workspace = WORK / "workspace" / bug
        co = checkout(bug, workspace)
        if context["source"].get("digest") and source_digest(co.roots) != context["source"]["digest"]:
            return None, "the checkout's sources differ from the ones Step 2 read"
        javac = os.environ.get("SPECREPAIR_JAVAC") or (str(Path(co.java).with_name("javac")) if co.java != "java" else "javac")
        compiled = Javac(javac, co.classpath, SourceIndex(co.roots), work)
        compiled.checkout = co            # for the runtime check
        return compiled, ""
    except Exception as exc:
        return None, "no compiled checkout (" + str(exc)[:300] + ")"


def assess(context_path: Path, step3: Path, output: Path, model: str = MODEL, parallel: int = 6,
           use_javac: bool = True, require_typecheck: bool = False, rounds: int = ROUNDS, use_runtime: bool = RUNTIME) -> dict:
    """Step 4 for one bug: round 1 filters Step 3's specs, later rounds regenerate rejected clauses with feedback."""
    context = json.loads(context_path.read_text())
    specs = load((step3 / "specs.yaml").read_text()) if (step3 / "specs.yaml").exists() else []
    links = yaml.safe_load((step3 / "evidence.yaml").read_text()) if (step3 / "evidence.yaml").exists() else {}
    links = links or {}
    output.mkdir(parents=True, exist_ok=True)
    javac, unavailable = compiler(context, context["bug_id"], output / "javac") if use_javac else (None, "disabled (--no-javac)")
    started = time.monotonic()
    runtime_dir = (lambda n: output / "runtime" / ("round-" + str(n))) if use_runtime else (lambda n: None)
    records = run_round(context, specs, [links.get(s["method"]) or {} for s in specs], javac, unavailable, model, parallel, require_typecheck,
                        runtime_dir=runtime_dir(1))
    for record in records:
        record["round"] = 1
    total: dict = {}
    first = _usage([r.get("assessment") for r in records])
    _add(total, first)
    history = [dict(round=1, methods_assessed=len(records), clauses_kept=sum(map(kept_count, records)), **first)]
    save(output / "rounds" / "round-1.json", {"round": 1, "methods": records})
    methods = {m["method"]: m for m in context["methods"]}
    todo_of = lambda r: rejected(r) or uncovered(context, r)
    active = [i for i, r in enumerate(records) if todo_of(r) and r["method"] in methods]
    for number in range(2, max(rounds, 1) + 1):
        if not active:
            break
        with ThreadPoolExecutor(parallel) as pool:
            generated = list(pool.map(lambda i: generate_method(context, methods[records[i]["method"]], model, feedback(records[i], uncovered(context, records[i]))), active))
        todo, round_specs, round_links, round_locked, round_verdicts = [], [], [], [], []
        for i, g in zip(active, generated):
            if g["spec"] is None:
                continue
            spec, spec_links, locked, notes = merge(records[i].get("filtered") or {"method": records[i]["method"]},
                                                    records[i].get("filtered_evidence") or {}, g["spec"], g["evidence"] or {})
            g["log"]["merge_notes"], g["log"]["rationale"] = notes, g["rationale"]
            if len(clauses(spec)) == len(locked):
                continue
            todo.append(i)
            round_specs.append(spec)
            round_links.append(spec_links)
            round_locked.append(locked)
            round_verdicts.append(locked_verdicts(records[i]))
        results = run_round(context, round_specs, round_links, javac, unavailable, model, parallel, require_typecheck,
                            round_locked, round_verdicts, runtime_dir(number))
        accepted, active = [], []
        for i, new in zip(todo, results):
            new["round"] = number
            if improves(records[i], new):
                records[i] = new
                accepted.append(new["method"])
                if todo_of(new):
                    active.append(i)
        used = _usage([g["log"] for g in generated] + [g["log"].get("internal_request") for g in generated] + [r.get("assessment") for r in results])
        _add(total, used)
        history.append(dict(round=number, methods_regenerated=len(generated), methods_assessed=len(todo), methods_accepted=len(accepted),
                            clauses_kept=sum(map(kept_count, records)), **used))
        save(output / "rounds" / ("round-%d.json" % number),
             {"round": number, "generation": [g["log"] for g in generated], "methods": results, "accepted": accepted})
    # Last: each method's kept clauses checked together for contradictions with each other and with the evidence.
    with ThreadPoolExecutor(parallel) as pool:
        checked = list(pool.map(lambda r: consistency(context, r, model), records))
    for record, result in zip(records, checked):
        record["consistency"] = result
    _add(total, _usage([c["log"] for c in checked if c["log"]]))
    history.append({"consistency": sum(len(c["dropped"]) for c in checked)})
    filtered = [r["filtered"] for r in records if r.get("filtered")]
    (output / "filtered-specs.yaml").write_text(dump(filtered) if filtered else "")
    save(output / "filtered-status.json", {r["method"]: r.get("filtered_status") or {} for r in records if r.get("filtered")})
    (output / "filtered-evidence.yaml").write_text(dump({r["method"]: r["filtered_evidence"] for r in records if r.get("filtered")}, many=False) if filtered else "")
    rows = [row for r in records for row in r["clauses"]]
    without_spec = sorted({m["method"] for m in context["methods"]} - {s["method"] for s in specs})
    summary = {"bug_id": context["bug_id"], "model": model, "javac": unavailable or "used",
               "methods": len(records), "methods_with_kept_clauses": len(filtered),
               "status": {s: sum(r["status"] == s for r in records) for s in ("FILTERED", "NO_CLAUSE_KEPT", "INSUFFICIENT_EVIDENCE")},
               "methods_without_candidate_spec": len(without_spec),
               "clauses": len(rows), "decisions": {d: sum(row["decision"] == d for row in rows) for d in ("kept", "rejected", "unresolved")},
               "revised": sum(row["revision"] is not None for row in rows),
               "deterministic": {s: sum((row["deterministic"] or {}).get("status") == s for row in rows) for s in ("pass", "fail", "unknown", "skipped")},
               "verdicts": {v: sum((row["assessment"] or {}).get("verdict") == v for row in rows) for v in VERDICTS},
               "fallback": not filtered, "max_rounds": rounds, "rounds": history, **total,
               "seconds": round(time.monotonic() - started)}
    save(output / "assessment-log.json", {"summary": summary, "methods": records, "methods_without_candidate_spec": without_spec,
                                          "note": "Deterministic checks and an evidence assessment; not a proof of correctness. "
                                                  "Filtered clause IDs are renumbered: see filtered_id per clause."})
    save(output / "summary.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Step 4: check and filter candidate specifications")
    parser.add_argument("steps12", type=Path, help="directory with <bug>/context.json")
    parser.add_argument("step3", type=Path, help="directory with <bug>/specs.yaml and evidence.yaml")
    parser.add_argument("bugs", nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--parallel", type=int, default=6, help="assessor requests in parallel")
    parser.add_argument("--no-javac", action="store_true", help="skip the compile checks (scope/symbols/types become unknown)")
    parser.add_argument("--require-typecheck", action="store_true", help="keep only clauses whose compile check passed")
    parser.add_argument("--rounds", type=int, default=ROUNDS, help="generation-check rounds (1 = filter Step 3's specs only)")
    parser.add_argument("--no-runtime", action="store_true", help="skip running the tests with the clauses compiled in")
    args = parser.parse_args(argv)
    for bug in args.bugs:
        if (args.output / bug / "summary.json").exists():
            print(json.dumps({"bug_id": bug, "skipped": "already assessed"}), flush=True)
            continue
        try:
            result = assess(args.steps12 / bug / "context.json", args.step3 / bug, args.output / bug, args.model, args.parallel,
                            not args.no_javac, args.require_typecheck, args.rounds, RUNTIME and not args.no_runtime)
        except Exception as exc:
            result = {"bug_id": bug, "status": "FAILED", "error": str(exc)[:1500]}
            save(args.output / bug / "failure.json", result)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
