"""Step 3 — plain-language clauses for the failing-test assertions examples.py could not turn into Java.

examples.py derives a Java clause only when an assertion checks a direct call on fixed values. Most failing
tests check a value built over several steps, inside a helper, or on another object, and give nothing there.
For those assertions the model restates, in words, what the test requires of one selected method
(`checkable: false`, `from-test`: the assertion). A second request, with a different prompt, compares each
statement with the test code; only those it finds accurate are kept. Kept statements are treated like the
mechanically derived clauses: they are not assessed again and the final consistency pass never drops them.

Ground-truth fault locations and fixes are never read.
"""
from __future__ import annotations

import json
import os

from .check import CODE_LIKE
from .generate import MODEL, ask, evidence_item, expectation_text
from .spec import TYPE_NAME

ENABLED = os.environ.get("SPECREPAIR_PROSE", "1") != "0"
MAX_CLAUSES = 8            # per failing test
MAX_DOC = 1500

DESCRIBE = """You restate what a failing JUnit test requires, in plain English, as clauses about the Java methods listed.
The test's expected values are the intended behaviour: the program has a bug, so the current code may not meet them.
For each assertion listed under TO DESCRIBE, write at most one clause about ONE listed method whose result or effect the
assertion checks:
- kind "ensures": what the method must return, or what must hold after it returns, for the test's inputs. Name the inputs
  concretely (the receiver as the test builds it, the argument values) and give the expected value exactly as in the test.
- kind "signals": only for a test that expects an exception: the exception (fully qualified type) in "exception", and in
  "text" the inputs under which the method must throw it.
Write sentences, not code: no ==, !=, &&, ||, semicolons or braces; quote literal values as they appear in the test.
Say only what the test checks. Do not generalize beyond its inputs, do not explain the bug, and do not describe what the
current code returns. Skip an assertion when you cannot tell which listed method the checked value comes from, or when it
checks the test's own set-up rather than a listed method. assertEquals(expected, actual): the first argument is the
expected value.
Answer with one JSON object: {"clauses": [{"assertion": "<an id under TO DESCRIBE>", "method": "<a signature exactly as
listed>", "kind": "ensures" or "signals", "exception": "<signals only>", "text": "..."}]}"""

VERIFY = """You check statements that claim to restate what a failing JUnit test requires of a Java method. The program has a
bug, so the test's expected values, not the current results, are what is required. For each statement decide:
- "accurate": the test, as written, checks exactly this of this method for these inputs (receiver, arguments, expected value);
- "inaccurate": it misstates the test: a wrong value, method, input or exception, expected and actual swapped, more than the
  test checks, or the result the buggy code currently produces;
- "unsure": the test code does not let you tell.
assertEquals(expected, actual): the first argument is the expected value; a failure message's "expected"/"but was" labels
follow the argument order.
Answer with one JSON object: {"verdicts": [{"index": <number>, "verdict": "accurate" | "inaccurate" | "unsure", "reason": "..."}]}"""


def unconverted(context: dict) -> list[tuple[dict, list[str]]]:
    """Failing tests and their assertion IDs that no mechanically derived clause restates (the test source ID stands for
    a test that expects an exception and got no derived signals clause)."""
    rows = [r for method_rows in (context.get("derived") or {}).values() for r in method_rows]
    covered = {e for r in rows for e in r.get("evidence") or []}
    out = []
    for test in context.get("tests", []):
        todo = [a for a in test.get("assertions", []) if a not in covered]
        if test.get("expects_exception") and test.get("source") and not any(
                r.get("kind") == "signals" and r.get("test") == test["trigger"] for r in rows):
            todo.append(test["source"])
        if todo:
            out.append((test, todo))
    return out


def _methods_text(context: dict) -> str:
    ev = {e["id"]: e for e in context["evidence"]}
    parts = []
    for m in context["methods"]:
        doc = ev.get(m["evidence"].get("doc") or "", {}).get("text", "")
        executed = " (executed by the failing test)" if m["selection"].get("executed") else ""
        parts.append("- " + m["method"] + executed + "\n  " + m["declaration"] + ("\n  " + doc[:MAX_DOC].replace("\n", "\n  ") if doc else ""))
    return "SELECTED METHODS\n" + "\n".join(parts) + "\n\n"


def _test_text(context: dict, test: dict) -> str:
    ev = {e["id"]: e for e in context["evidence"]}
    parts = ["FAILING TEST " + test["trigger"] + "\n", expectation_text(test)]
    if test.get("expects_exception") is True:
        parts.append("This test expects an exception.\n")
    elif test.get("expects_exception") is False:
        parts.append("This test expects a normal result, not an exception.\n")
    for eid, label, limit in [(test.get("source"), "Test source", 6000)] + [(h, "Test helper", 3000) for h in test.get("helpers", [])] \
            + [(test.get("failure"), "Failure output", 3000)]:
        if eid and eid in ev:
            parts.append(evidence_item(ev[eid], label, limit))
    return "".join(parts)


def _json(raw: str, key: str) -> list:
    try:
        answer = json.loads(raw)
    except ValueError:
        return []
    items = answer.get(key) if isinstance(answer, dict) else None
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def valid(item: dict, allowed: set[str], methods: set[str], expects_exception) -> str:
    """Why a described clause is unusable ("" if usable)."""
    text = str(item.get("text") or "").strip()
    if item.get("assertion") not in allowed:
        return "assertion is not one to describe"
    if item.get("method") not in methods:
        return "method is not a selected method"
    if item.get("kind") not in ("ensures", "signals"):
        return "kind must be ensures or signals"
    if item["kind"] == "signals" and (expects_exception is not True or not TYPE_NAME.match(str(item.get("exception") or ""))):
        return "signals needs a test that expects an exception and a fully qualified exception type"
    if not text or text.lower().strip(".") in ("true", "false", "none"):
        return "empty statement"
    if CODE_LIKE.search(text):
        return "written as code"
    return ""


def describe(context: dict, test: dict, todo: list[str], model: str) -> tuple[list[dict], dict]:
    """The model's plain-language clauses for one failing test's unconverted assertions, and the request log."""
    ev = {e["id"]: e for e in context["evidence"]}
    listed = "".join(("[" + a + "] " + ev[a]["text"] if a in ev else "[" + a + "]") + "\n" for a in todo)
    user = (_methods_text(context) + _test_text(context, test) + "TO DESCRIBE\n" + listed
            + "\nState what the test requires of the listed methods for these assertions. Answer with the JSON object only.")
    log: dict = {"test": test["trigger"], "to_describe": todo}
    try:
        raw, usage = ask([{"role": "system", "content": DESCRIBE}, {"role": "user", "content": user}], model)
    except Exception as exc:
        log["error"] = str(exc)[:500]
        return [], log
    log.update(usage=usage, response=raw)
    methods = {m["method"] for m in context["methods"]}
    rows, problems = [], []
    for item in _json(raw, "clauses")[:MAX_CLAUSES]:
        why = valid(item, set(todo), methods, test.get("expects_exception"))
        if why:
            problems.append(why)
            continue
        if any(r["method"] == item["method"] and r["text"] == item["text"].strip() for r in rows):
            continue
        rows.append({"test": test["trigger"], "assertion": item["assertion"], "method": item["method"], "kind": item["kind"],
                     "exception": str(item.get("exception") or "").strip(), "text": item["text"].strip()})
    log["problems"] = problems
    return rows, log


def verify(context: dict, test: dict, rows: list[dict], model: str) -> tuple[list[dict], dict]:
    """The statements a separate check finds accurate against the test code."""
    if not rows:
        return [], {}
    listed = "".join("%d. method %s, assertion %s: %s%s\n" % (i, r["method"], r["assertion"],
                                                             ("throws " + r["exception"] + " when " if r["kind"] == "signals" else ""), r["text"])
                     for i, r in enumerate(rows, 1))
    user = _test_text(context, test) + "STATEMENTS\n" + listed + "\nAnswer with the JSON object only."
    log: dict = {"test": test["trigger"]}
    try:
        raw, usage = ask([{"role": "system", "content": VERIFY}, {"role": "user", "content": user}], model)
    except Exception as exc:
        log["error"] = str(exc)[:500]
        return [], log
    log.update(usage=usage, response=raw)
    verdicts = {v.get("index"): v for v in _json(raw, "verdicts")}
    kept = []
    for i, row in enumerate(rows, 1):
        v = verdicts.get(i) or {}
        row["verdict"], row["reason"] = v.get("verdict", "missing"), str(v.get("reason", ""))[:300]
        if row["verdict"] == "accurate":
            kept.append(row)
    log["verdicts"] = [{k: r[k] for k in ("method", "assertion", "text", "verdict", "reason")} for r in rows]
    return kept, log


def derive(context: dict, model: str = MODEL) -> tuple[dict[str, list[dict]], list[dict]]:
    """Verified plain-language clauses per method, and the request logs."""
    out: dict[str, list[dict]] = {}
    logs = []
    if not ENABLED:
        return out, logs
    for test, todo in unconverted(context):
        rows, described = describe(context, test, todo, model)
        kept, checked = verify(context, test, rows, model)
        logs.append({"describe": described, "verify": checked, "kept": len(kept)})
        for row in kept:
            row["evidence"] = [row["assertion"]] + ([test["source"]] if test.get("source") and test["source"] != row["assertion"] else [])
            out.setdefault(row["method"], []).append(row)
    return out, logs


def to_clauses(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """(ensures, signals) items: natural-language, marked with the assertion they restate."""
    ensures = [{"expr": r["text"], "checkable": False, "from-test": r["assertion"]} for r in rows if r["kind"] == "ensures"]
    signals = [{"exception": r["exception"], "when": r["text"], "checkable": False, "from-test": r["assertion"]} for r in rows if r["kind"] == "signals"]
    return ensures, signals
