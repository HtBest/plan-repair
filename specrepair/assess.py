"""Step 4 — check and filter candidate specifications.

  python -m specrepair.assess STEPS12_DIR STEP3_DIR BUG [BUG ...] --output OUT

Reads a bug's `context.json` (Step 2) and `specs.yaml` / `evidence.yaml`
(Step 3), then for every clause:

1. deterministic checks (`check.py`): format, Java syntax, purity, pre/post
   state, obvious tautologies/contradictions, and scope/symbols/types by
   compiling the fragments in context with javac against the bug's compiled
   checkout (unknown when that context is missing);
2. LLM assessment against the source evidence: evidence support, intended
   (not buggy) behaviour, pre/post-state usage, logical consistency,
   unsupported implementation requirements and the null-check distinction.
   Verdict supported / contradicted / insufficient_evidence with a short
   explanation and evidence references. The assessor may revise a clause
   narrowly; the verdict then refers to the revised clause;
3. final checks: revised clauses rerun the deterministic checks; supported
   clauses that pass the required checks are kept, everything else is
   recorded as rejected or unresolved;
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
import time
from typing import Any

import yaml

from .check import Javac, check_spec, declared, names, texts
from .generate import MODEL, ask, canonical, dump, evidence_item, evidence_text, generate_method
from .spec import checkable, clauses, evidence_problems, load, problems
from .tools import WORK, save

VERDICTS = ("supported", "contradicted", "insufficient_evidence")
ASPECTS = ("evidence_support", "intended_behaviour", "state_usage", "consistency", "implementation_requirement", "null_check")
EVALUATED_AT = {"requires": "method entry", "condition": "normal return (ret = return value)",
                "internal-conditions": "the anchored statement", "signals": "method entry; the method must then throw"}
MAX_ATTEMPTS = 2
ROUNDS = int(os.environ.get("SPECREPAIR_ROUNDS", "3"))   # generation-check rounds; 1 = filter only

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
  counts, but one test value must not be generalized without supporting evidence.
- state_usage: entry clauses use only the pre-state; post-state is read through ret, fields and post-ghosts; old values
  through pre-ghosts.
- consistency: consistent with the other clauses and with documented exceptions; not a tautology.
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
    return "\n  ".join(lines)


def prompt(context: dict, spec: dict, links: dict, det: dict, locked: frozenset = frozenset()) -> str:
    method = next((m for m in context["methods"] if m["method"] == spec["method"]), None)
    text, shown = evidence_text(context, method) if method else ("TARGET METHOD: " + spec["method"] + " (not among the selected methods)\n\n", [])
    ev = {e["id"]: e for e in context["evidence"]}
    cited = dict.fromkeys(r for refs in links.values() for r in refs if r in ev and r not in shown)
    text += "".join(evidence_item(ev[r], "Cited evidence", 3000) for r in cited)
    text += "SPECIFICATION UNDER ASSESSMENT (extended four-field format)\n" + dump([spec]) + "\n"
    for cid, field, clause in clauses(spec):
        if cid in locked:
            text += ("CLAUSE " + cid + " (" + field + ", kept in an earlier round; context only, do not assess)\n"
                     + (clause.rstrip() + "\n" if isinstance(clause, str) else dump(clause, many=False)) + "\n")
            continue
        text += ("CLAUSE " + cid + " (" + field + ", evaluated at " + EVALUATED_AT[field] + ")\n"
                 + (clause.rstrip() + "\n" if isinstance(clause, str) else dump(clause, many=False)) + "Cites: " + ", ".join(links.get(cid, [])) + "\n"
                 + "Deterministic checks: " + _summary(det["clauses"].get(cid, {})) + "\n\n")
    if det.get("notes"):
        text += "Spec-level notes: " + "; ".join(det["notes"]) + "\n\n"
    return text + "Assess every clause (" + ", ".join(cid for cid, _, _ in clauses(spec) if cid not in locked) + "). Answer with the JSON object only."


# --- answers -------------------------------------------------------------------------

def answer_problems(answer: Any, ids: list[str]) -> list[str]:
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
        if item.get("revision") is not None and not isinstance(item["revision"], dict):
            out.append(item["id"] + ": revision must be null or an object")
        for value in (item.get("evidence"), (item.get("revision") or {}).get("evidence") if isinstance(item.get("revision"), dict) else None):
            if value is not None and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
                out.append(item["id"] + ": evidence must be a list of evidence ids")
    out += ["missing verdict for " + cid for cid in ids if cid not in seen]
    return out


TEXT_KEYS = {"requires": ("expr",), "condition": ("expr",), "signals": ("when",), "internal-conditions": ("when", "condition")}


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
    if field in ("requires", "condition") and set(body) == {"expr"}:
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
    """One assessor conversation for one method spec (`locked` clauses are not assessed again)."""
    ids = [cid for cid, _, _ in clauses(spec) if cid not in locked]
    user = prompt(context, spec, links, det, locked)
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
    log = {"model": model, "prompt_sha256": hashlib.sha256(user.encode()).hexdigest(), "prompt_chars": len(user), "attempts": []}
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
                answer["clauses"] = [c for c in answer["clauses"] if not (isinstance(c, dict) and c.get("id") in locked)]
            found = answer_problems(answer, ids)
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


def decide(det: dict, verdict: dict | None, require_typecheck: bool) -> tuple[str, str]:
    """(kept | rejected | unresolved, reason) for one clause after assessment and final checks."""
    if verdict is None:
        return "unresolved", "no assessor verdict"
    if det["status"] == "fail":
        failed = [name + ": " + "; ".join(r["problems"]) for name, r in det["checks"].items() if r["status"] == "fail"]
        return "rejected", "deterministic checks failed (" + " | ".join(failed)[:500] + ")"
    if verdict["verdict"] == "contradicted":
        return "rejected", "assessor: contradicted"
    if verdict["verdict"] == "insufficient_evidence":
        return "unresolved", "assessor: insufficient evidence"
    if det["status"] == "unknown" and require_typecheck:
        unknown = [name + ": " + "; ".join(r["problems"]) for name, r in det["checks"].items() if r["status"] == "unknown"]
        return "unresolved", "required checks undecided (" + " | ".join(unknown)[:500] + ")"
    return "kept", "supported" + (" (checks undecided: " + ", ".join(n for n, r in det["checks"].items() if r["status"] == "unknown") + ")"
                                  if det["status"] == "unknown" else "")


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
    for field in ("internal-conditions", "signals"):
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
        if is_revision(field, revision):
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
        decision, reason = decide(current, verdict, require_typecheck) if current else ("rejected", "not checked")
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
    record.update(status="FILTERED", filtered=filtered, filtered_evidence=filtered_links,
                  filtered_problems=problems(filtered) + evidence_problems(filtered, filtered_links, context))
    return record


# --- later rounds ------------------------------------------------------------------------

FIELDS = ("requires", "condition", "internal-conditions", "signals")


def rejected(record: dict) -> list[dict]:
    """Clause rows worth another round: failed checks or contradicted (insufficient evidence is not retried)."""
    return [row for row in record.get("clauses") or [] if row["decision"] == "rejected"]


def _declared(text: str) -> set[str]:
    try:
        return declared(text) if text else set()
    except Exception:
        return set()


def _show(clause: Any) -> str:
    return clause.strip() if isinstance(clause, str) else json.dumps(clause, ensure_ascii=False)


def feedback(record: dict) -> str:
    """This step's result for one method, added to the next round's generation prompt (no ground truth, no test runs)."""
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
    parts.append("Rejected clauses:\n")
    for row in rejected(record):
        judged = (row.get("revision") or {}).get("clause", row["clause"])
        assessment = row.get("assessment") or {}
        aspects = [k for k, v in (assessment.get("aspects") or {}).items() if v == "problem"]
        parts.append("- " + row["field"] + ": " + _show(judged) + "\n  reason: " + row["reason"]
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


def run_round(context: dict, specs: list[dict], method_links: list[dict], javac: Javac | None, unavailable: str, model: str,
              parallel: int, require_typecheck: bool, locked: list[frozenset] | None = None,
              verdicts: list[dict] | None = None) -> list[dict]:
    """Steps 4.1-4.3 for a list of method specs; locked clauses are rechecked but not assessed again."""
    locked = locked or [frozenset()] * len(specs)
    verdicts = verdicts or [{}] * len(specs)
    # javac runs one at a time (sequential here and in finish); assessor requests run in parallel.
    dets = [None if "insufficient_evidence" in s else check_spec(s, l, context, javac, unavailable) for s, l in zip(specs, method_links)]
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
        return Javac(javac, co.classpath, SourceIndex(co.roots), work), ""
    except Exception as exc:
        return None, "no compiled checkout (" + str(exc)[:300] + ")"


def assess(context_path: Path, step3: Path, output: Path, model: str = MODEL, parallel: int = 6,
           use_javac: bool = True, require_typecheck: bool = False, rounds: int = ROUNDS) -> dict:
    """Step 4 for one bug: round 1 filters Step 3's specs, later rounds regenerate rejected clauses with feedback."""
    context = json.loads(context_path.read_text())
    specs = load((step3 / "specs.yaml").read_text()) if (step3 / "specs.yaml").exists() else []
    links = yaml.safe_load((step3 / "evidence.yaml").read_text()) if (step3 / "evidence.yaml").exists() else {}
    links = links or {}
    output.mkdir(parents=True, exist_ok=True)
    javac, unavailable = compiler(context, context["bug_id"], output / "javac") if use_javac else (None, "disabled (--no-javac)")
    started = time.monotonic()
    records = run_round(context, specs, [links.get(s["method"]) or {} for s in specs], javac, unavailable, model, parallel, require_typecheck)
    for record in records:
        record["round"] = 1
    total: dict = {}
    first = _usage([r.get("assessment") for r in records])
    _add(total, first)
    history = [dict(round=1, methods_assessed=len(records), clauses_kept=sum(map(kept_count, records)), **first)]
    save(output / "rounds" / "round-1.json", {"round": 1, "methods": records})
    methods = {m["method"]: m for m in context["methods"]}
    active = [i for i, r in enumerate(records) if rejected(r) and r["method"] in methods]
    for number in range(2, max(rounds, 1) + 1):
        if not active:
            break
        with ThreadPoolExecutor(parallel) as pool:
            generated = list(pool.map(lambda i: generate_method(context, methods[records[i]["method"]], model, feedback(records[i])), active))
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
                            round_locked, round_verdicts)
        accepted, active = [], []
        for i, new in zip(todo, results):
            new["round"] = number
            if improves(records[i], new):
                records[i] = new
                accepted.append(new["method"])
                if rejected(new):
                    active.append(i)
        used = _usage([g["log"] for g in generated] + [r.get("assessment") for r in results])
        _add(total, used)
        history.append(dict(round=number, methods_regenerated=len(generated), methods_assessed=len(todo), methods_accepted=len(accepted),
                            clauses_kept=sum(map(kept_count, records)), **used))
        save(output / "rounds" / ("round-%d.json" % number),
             {"round": number, "generation": [g["log"] for g in generated], "methods": results, "accepted": accepted})
    filtered = [r["filtered"] for r in records if r.get("filtered")]
    (output / "filtered-specs.yaml").write_text(dump(filtered) if filtered else "")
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
    args = parser.parse_args(argv)
    for bug in args.bugs:
        if (args.output / bug / "summary.json").exists():
            print(json.dumps({"bug_id": bug, "skipped": "already assessed"}), flush=True)
            continue
        try:
            result = assess(args.steps12 / bug / "context.json", args.step3 / bug, args.output / bug, args.model, args.parallel,
                            not args.no_javac, args.require_typecheck, args.rounds)
        except Exception as exc:
            result = {"bug_id": bug, "status": "FAILED", "error": str(exc)[:1500]}
            save(args.output / bug / "failure.json", result)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
