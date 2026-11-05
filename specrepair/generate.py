"""Step 3 — generate candidate specifications from a bug's `context.json`.

One LLM request per selected method. The model sees the method's collected
evidence (documentation, comments, declaring type, overridden contracts,
related methods, failing tests) and returns either clauses in the extended
four-field format or `insufficient_evidence` with a reason. Every clause
cites the evidence IDs it rests on; the citations are split off into a
separate clause-to-evidence mapping. Format problems found by `spec.py` are
sent back for up to MAX_REPAIRS corrections; whatever remains is recorded.
Step 4 calls `generate_method` again with feedback on rejected clauses (later
rounds); the output of this module is always the first round.

Ground-truth fault locations and fixes are never read.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
from pathlib import Path
import time
import urllib.request

import yaml

from .spec import clauses, evidence_problems, java_problems, problems
from .tools import save

MODEL = os.environ.get("SPECREPAIR_MODEL", "gpt-6.1-sol")
BASE_URL = os.environ.get("SPECREPAIR_BASE_URL", "https://api.cleanai.vip/v1")
KEY_ENV = os.environ.get("SPECREPAIR_API_KEY_ENV", "CLEANAI_API_KEY")
MAX_REPAIRS = 2
MAX_TEXT = 6000            # per evidence item in the prompt
MAX_TRACE = 4000

SYSTEM = """You write specifications of the INTENDED behaviour of one Java method, for an automated program repair tool.
The program contains a bug. The method's implementation is the code under repair: use it only to understand structure
(names, types, fields, control flow). Never describe what the buggy code does as if it were correct.
Base every clause on documentation, comments, overridden/interface contracts, callers' expectations, or the failing tests.
Do not generalize a test-specific expected value unless documentation or other evidence supports the general rule.
If the evidence supports no clause, answer insufficient_evidence with a reason. That is a valid, useful outcome.

Format (arXiv:2507.10182 four fields, extended). All fields optional except method:
- import: Java imports the fragments need.
- requires: entry obligations on the caller, only when evidence states them. Java boolean expressions over parameters and fields.
- pre-ghost: Java declarations capturing pre-state values at entry, e.g. "int oldSize = this.items.size();".
- post-ghost: Java declarations computed after a normal return; `ret` is the return value.
- condition: one Java boolean expression that must hold after a normal return (may use ret, ghosts, parameters, fields).
- signals: documented exceptional exits only: {exception: fully qualified type, when: Java boolean condition on the inputs}.
  Never also write a requires that excludes the same input.
- internal-conditions: a condition that must hold when execution reaches a statement inside the method or a callee:
  {location: {file, method: full signature as in the input (e.g. pkg.Cls.name(java.lang.String, int)),
              anchor: exact code fragment of that statement, position: before|after, line (optional)},
   binds (optional, needs position after): {name: expression that occurs in the anchor}, when: path condition or "true",
   condition: Java boolean expression}.
- checkable: false on a clause whose when/expr/condition text is a documented natural-language condition that cannot be
  written in Java; such a clause must cite documentation evidence. condition may then be {"expr": "...", "checkable": false}.
  Every clause without checkable: false must be a syntactically valid Java expression.
Null checks: a comment like "x may be null" is not a spec. Choose by evidence: caller must not pass null -> requires;
documented default result -> condition; documented exception -> signals; nothing documented -> no clause about it.
Prefer few, precise, well-supported clauses over many weak ones. Use only methods and fields that exist; methods called in
clauses must be side-effect free (getters, size(), length, equals, contains, ...).

Answer with one JSON object:
{"method": "<the method signature given>",
 "insufficient_evidence": null or "<reason>", "insufficient_evidence_refs": [evidence ids considered],
 "import": "", "pre-ghost": "", "post-ghost": "",
 "requires": [{"expr": "...", "checkable": true, "evidence": ["<id>", ...], "rationale": "..."}],
 "condition": null or {"expr": "...", "checkable": true, "evidence": [...], "rationale": "..."},
 "signals": [{"exception": "...", "when": "...", "checkable": true, "evidence": [...], "rationale": "..."}],
 "internal-conditions": [{"location": {...}, "binds": {}, "when": "true", "condition": "...", "checkable": true,
                          "evidence": [...], "rationale": "..."}]}
Evidence ids must be copied exactly from the [id] labels in the input. When insufficient_evidence is set, leave all clause
fields empty."""

EXAMPLE = """Example (invented, for format only):
Input method: shop.Stock.take(java.lang.String, int)
Documentation: "Removes count items of sku. @return the remaining quantity @throws IllegalArgumentException if count is
negative @throws NoSuchElementException if sku is not stocked"
Answer:
{"method": "shop.Stock.take(java.lang.String, int)", "insufficient_evidence": null, "insufficient_evidence_refs": [],
 "import": "", "pre-ghost": "int before = this.quantities.getOrDefault(sku, 0);", "post-ghost": "",
 "requires": [],
 "condition": {"expr": "ret == before - count && ret == this.quantities.get(sku)", "evidence": ["doc:shop.Stock.take(java.lang.String, int)"], "rationale": "documented return value"},
 "signals": [{"exception": "java.lang.IllegalArgumentException", "when": "count < 0", "checkable": true, "evidence": ["doc:shop.Stock.take(java.lang.String, int)"], "rationale": "documented"},
             {"exception": "java.util.NoSuchElementException", "when": "!this.quantities.containsKey(sku)", "checkable": true, "evidence": ["doc:shop.Stock.take(java.lang.String, int)"], "rationale": "documented"}],
 "internal-conditions": []}"""


NOISE = ("org.apache.tools.ant.", "junit.framework.", "org.junit.", "sun.reflect.", "jdk.internal.", "java.base/jdk.internal.",
         "java.lang.reflect.", "java.base/java.lang.reflect.", "org.mockito.internal.runners.", "org.gradle.")


def _trace(text: str) -> str:
    """Failure output without test-runner and reflection frames."""
    lines, dropped = [], 0
    for line in text.splitlines():
        if line.strip().startswith("at ") and line.strip()[3:].startswith(NOISE):
            dropped += 1
            continue
        lines.append(line)
    return "\n".join(lines) + ("\n\t[" + str(dropped) + " test-runner frames omitted]" if dropped else "")


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[:limit] + "\n... [truncated " + str(len(text) - limit) + " characters]"


def evidence_item(e: dict, label: str = "", limit: int = MAX_TEXT) -> str:
    """One evidence item as shown to the model, labelled with its ID."""
    where = (e.get("file") or "") + (":" + str(e["start_line"]) if e.get("start_line") else "")
    note = (" (" + e["note"] + ")") if e.get("note") else ""
    text = _trace(e["text"]) if e["kind"] == "failure" else e["text"]
    return "[" + e["id"] + "] " + label + (" " + where if where else "") + note + "\n" + _clip(text, limit) + "\n\n"


def prompt(context: dict, method: dict, feedback: str = "") -> str:
    """The user message for one selected method (`feedback`: Step 4's result of an earlier round)."""
    text, _ = evidence_text(context, method)
    return text + feedback + "Write the specification of " + method["method"] + ". Answer with the JSON object only."


def evidence_text(context: dict, method: dict) -> tuple[str, list[str]]:
    """The collected evidence of one selected method (shared by Steps 3 and 4), and the IDs shown."""
    ev = {e["id"]: e for e in context["evidence"]}
    shown: list[str] = []

    def item(eid: str, label: str = "", limit: int = MAX_TEXT) -> str:
        e = ev.get(eid)
        if e is None or eid in shown:
            return ""
        shown.append(eid)
        return evidence_item(e, label, limit)

    parts = ["TARGET METHOD: " + method["method"] + "\nDeclaration: " + method["declaration"] + "\nFile: " + method["file"]
             + "\nWhy selected (dependency analysis, not a bug location): " + "; ".join(method["selection"]["reasons"]) + "\n\n"]
    for kind in ("doc", "comments", "code"):
        if kind in method["evidence"]:
            parts.append(item(method["evidence"][kind], {"doc": "Documentation", "comments": "Inline comments", "code": "Implementation"}[kind]))
    for parent in method.get("overrides", []):
        parts.append(item(parent["evidence"], "Contract of overridden/implemented " + parent["method"]))
    for other in method.get("siblings", []):
        parts.append(item(other["evidence"], "Other overload " + other["method"] + " (documentation and implementation)", 3000))
    for other in method.get("peers", []):
        parts.append(item(other["evidence"], "Peer method of the same shape " + other["method"] + " (documentation and implementation)", 3000))
    if method.get("declaring_type"):
        parts.append(item(method["declaring_type"]["evidence"], "Declaring type outline", 8000))
        for sup in method["declaring_type"].get("supertypes", []):
            if sup.get("evidence"):
                parts.append(item(sup["evidence"], "Supertype " + sup.get("type", ""), 3000))
    others = {m["method"]: m for m in context["methods"]}
    related = sorted(set(method.get("callers", [])) | set(method.get("callees", [])))
    for name in related:
        other = others.get(name)
        if other is None:
            continue
        role = "caller" if name in method.get("callers", []) else "callee"
        for kind in ("doc", "code"):
            if kind in other["evidence"]:
                parts.append(item(other["evidence"][kind], "Related " + role + " " + ("documentation" if kind == "doc" else "implementation"), 3000))
    deps = [d for d in method.get("dependencies", [])][:30]
    if deps:
        parts.append("Dependency relationships (from static analysis):\n" + "\n".join(
            "- " + d["from"] + " -> " + d["to"] + " (" + d["kind"] + ")" for d in deps) + "\n\n")
    for test in context["tests"]:
        parts.append("FAILING TEST " + test["trigger"] + "\n")
        if test.get("failure_location"):
            loc = test["failure_location"]
            parts.append("Failure observed at " + str(loc.get("method")) + " line " + str(loc.get("line")) + ": " + str(loc.get("message", ""))[:500] + "\n")
        for key in ("source",):
            if test.get(key):
                parts.append(item(test[key], "Test source", 5000))
        for hid in test.get("helpers", []):
            parts.append(item(hid, "Test helper", 3000))
        for aid in test.get("assertions", []):
            parts.append(item(aid, "Assertion"))
        if test.get("failure"):
            parts.append(item(test["failure"], "Failure output", MAX_TRACE))
    return "".join(p for p in parts if p), shown


def to_spec(answer: dict, signature: str) -> tuple[dict, dict, dict]:
    """Model answer -> (spec, clause-to-evidence mapping, rationales)."""
    spec: dict = {"method": signature}
    links: dict = {}
    why: dict = {}
    reason = answer.get("insufficient_evidence")
    if isinstance(reason, str) and reason.strip():
        spec["insufficient_evidence"] = reason.strip()
        links["insufficient_evidence"] = list(answer.get("insufficient_evidence_refs") or [])
        return spec, links, why
    for field in ("import", "pre-ghost", "post-ghost"):
        if isinstance(answer.get(field), str) and answer[field].strip():
            spec[field] = answer[field].strip()
    staged = []
    for r in answer.get("requires") or []:
        if isinstance(r, str):
            r = {"expr": r}
        staged.append(("requires", r))
    condition = answer.get("condition")
    if isinstance(condition, str):
        condition = {"expr": condition}
    if isinstance(condition, dict) and str(condition.get("expr", "")).strip():
        spec["condition"] = (condition["expr"].strip() if condition.get("checkable", True) is not False
                             else {"expr": condition["expr"].strip(), "checkable": False})
        links["condition"] = list(condition.get("evidence") or [])
        why["condition"] = condition.get("rationale", "")
    for s in answer.get("signals") or []:
        staged.append(("signals", s))
    for c in answer.get("internal-conditions") or []:
        staged.append(("internal-conditions", c))
    for field, clause in staged:
        if not isinstance(clause, dict):
            spec.setdefault(field, []).append(clause)
            continue
        cited, rationale = clause.get("evidence") or [], clause.get("rationale", "")
        body = {k: v for k, v in clause.items() if k not in ("evidence", "rationale")}
        if body.get("checkable", True) is True:
            body.pop("checkable", None)
        if field == "requires" and set(body) == {"expr"}:
            body = body["expr"]
        if field == "internal-conditions" and not body.get("binds"):
            body.pop("binds", None)
        spec.setdefault(field, []).append(body)
        cid = {"requires": "requires[%d]", "signals": "signals[%d]", "internal-conditions": "internal[%d]"}[field] % len(spec[field])
        links[cid] = list(cited)
        why[cid] = rationale
    return spec, links, why


def _key(eid: str) -> str:
    return re.sub(r"[\s()]|::", lambda m: "." if m.group(0) == "::" else "", eid)


def canonical(eid: str, context: dict) -> str:
    """Map a slightly misquoted evidence ID (e.g. '::' for '.', missing '()') to the real one."""
    known = {e["id"] for e in context["evidence"]}
    if eid in known:
        return eid
    matches = [k for k in known if _key(k) == _key(eid)]
    return matches[0] if len(matches) == 1 else eid


def ask(messages: list[dict], model: str = MODEL) -> tuple[str, dict]:
    body = json.dumps({"model": model, "messages": messages, "response_format": {"type": "json_object"}}).encode()
    request = urllib.request.Request(BASE_URL.rstrip("/") + "/chat/completions", body,
                                     {"Authorization": "Bearer " + os.environ[KEY_ENV], "Content-Type": "application/json"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                data = json.loads(response.read())
            return data["choices"][0]["message"]["content"], data.get("usage", {})
        except Exception as exc:          # transient relay/network errors
            if attempt == 4:
                raise
            time.sleep(10 * (attempt + 1))
            last = exc
    raise RuntimeError(str(last))


def generate_method(context: dict, method: dict, model: str = MODEL, feedback: str = "") -> dict:
    """One generation attempt (plus format repairs) for one selected method."""
    user = prompt(context, method, feedback)
    messages = [{"role": "system", "content": SYSTEM + "\n\n" + EXAMPLE}, {"role": "user", "content": user}]
    log = {"method": method["method"], "model": model, "prompt_sha256": hashlib.sha256(user.encode()).hexdigest(),
           "prompt_chars": len(user), "attempts": []}
    spec = links = why = None
    for attempt in range(MAX_REPAIRS + 1):
        started = time.monotonic()
        try:
            raw, usage = ask(messages, model)
        except Exception as exc:
            log["attempts"].append({"error": str(exc)[:500]})
            break
        record = {"usage": usage, "seconds": round(time.monotonic() - started, 1), "response": raw}
        try:
            answer = json.loads(raw)
            spec, links, why = to_spec(answer, method["method"])
            links = {cid: [canonical(r, context) for r in refs] for cid, refs in links.items()}
            found = problems(spec)
            found += evidence_problems(spec, links, context) + (java_problems(spec) if not found else [])
        except (ValueError, AttributeError, TypeError) as exc:
            found = ["answer is not the requested JSON object: " + str(exc)[:200]]
        record["problems"] = found
        log["attempts"].append(record)
        if not found:
            break
        messages += [{"role": "assistant", "content": raw},
                     {"role": "user", "content": "The answer has format problems:\n- " + "\n- ".join(found)
                      + "\nReturn the corrected JSON object only. Do not add clauses that the evidence does not support."}]
    final = log["attempts"][-1] if log["attempts"] else {}
    log["status"] = ("ERROR" if "error" in final or spec is None else
                     "FORMAT_PROBLEMS" if final.get("problems") else
                     "INSUFFICIENT_EVIDENCE" if "insufficient_evidence" in spec else "GENERATED")
    log["clauses"] = len(clauses(spec)) if spec and "insufficient_evidence" not in spec else 0
    return {"spec": spec, "evidence": links, "rationale": why, "log": log}


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(str, lambda d, s: d.represent_scalar("tag:yaml.org,2002:str", s, style="|" if "\n" in s else None))


def dump(documents: list, many: bool = True) -> str:
    return (yaml.dump_all if many else yaml.dump)(documents, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1000)


def generate(context_path: Path, output: Path, model: str = MODEL, parallel: int = 6) -> dict:
    """Step 3 for one bug: write candidate specs, the evidence mapping and a generation log."""
    context = json.loads(context_path.read_text())
    output.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(parallel) as pool:
        results = list(pool.map(lambda m: generate_method(context, m, model), context["methods"]))
    specs = [r["spec"] for r in results if r["spec"] is not None]
    (output / "specs.yaml").write_text(dump(specs))
    (output / "evidence.yaml").write_text(dump({r["spec"]["method"]: r["evidence"] for r in results if r["spec"]}, many=False))
    usage = [a.get("usage", {}) for r in results for a in r["log"]["attempts"]]
    summary = {"bug_id": context["bug_id"], "model": model, "methods": len(results),
               "status": {s: sum(r["log"]["status"] == s for r in results) for s in ("GENERATED", "INSUFFICIENT_EVIDENCE", "FORMAT_PROBLEMS", "ERROR")},
               "clauses": sum(r["log"]["clauses"] for r in results),
               "requests": len(usage), "prompt_tokens": sum(u.get("prompt_tokens", 0) for u in usage),
               "completion_tokens": sum(u.get("completion_tokens", 0) for u in usage)}
    save(output / "generation-log.json", {"summary": summary, "rationale": {r["log"]["method"]: r["rationale"] for r in results},
                                          "methods": [r["log"] for r in results],
                                          "note": "Candidate specifications; not yet checked or filtered (Step 4)."})
    save(output / "summary.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Step 3: generate candidate specifications")
    parser.add_argument("steps12", type=Path, help="directory with <bug>/context.json")
    parser.add_argument("bugs", nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--parallel", type=int, default=6)
    args = parser.parse_args(argv)
    for bug in args.bugs:
        if (args.output / bug / "summary.json").exists():
            print(json.dumps({"bug_id": bug, "skipped": "already generated"}), flush=True)
            continue
        try:
            result = generate(args.steps12 / bug / "context.json", args.output / bug, args.model, args.parallel)
        except Exception as exc:
            result = {"bug_id": bug, "status": "FAILED", "error": str(exc)[:1500]}
            save(args.output / bug / "failure.json", result)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
