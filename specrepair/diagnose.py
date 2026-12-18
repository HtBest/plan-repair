"""Step 3 (diagnosis-first variant) — a model agent that diagnoses the failure before writing specifications.

  python -m specrepair.diagnose STEPS12_DIR BUG [BUG ...] --workspaces DIR --output DIR [--python]

For each bug the agent works in one conversation, in four phases, with read-only tools over a filtered copy of the
buggy checkout (code with Javadoc, tests, test resources):

  1. diagnose why the failing test fails, as numbered facts with sources;
  2. audit the involved methods: documentation vs code vs tests vs related code, listing every inconsistency;
  3. list the plausible interpretations of the intended behaviour, weigh each against the evidence and choose;
  4. write the specification section: evidence, intended behaviour, every code location it covers, optional
     class-level properties, and at most 5 method specifications (natural language allowed).

The agent states intended behaviour, also where it differs from the current code or design, but writes no patch.
Inputs are the failing tests and their failure reports from Steps 1-2 (`context.json`) and the checkout; no fix
information. The copy leaves out version control, Defects4J metadata (which names the modified classes), build
output, and change logs / release notes (a buggy snapshot can already contain the fix's change-log entry).

Writes DIR/<bug>/spec.md (the section Step 5 renders for the `diagnosed_specs` configuration), phase<N>.md,
transcript.json and summary.json. `--python` adds a tool that runs model-written Python in the copy (30 s limit):
use it only on a disposable machine.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from .tools import save

MODEL = os.environ.get("SPECREPAIR_MODEL", "gpt-6.1-sol")
BASE_URL = os.environ.get("SPECREPAIR_BASE_URL", "https://api.cleanai.vip/v1")
KEY_ENV = os.environ.get("SPECREPAIR_API_KEY_ENV", "CLEANAI_API_KEY")
MAX_TOOL_TURNS = {1: 30, 2: 20, 3: 15, 4: 10}
TEXT_SUFFIXES = (".java", ".xml", ".properties", ".txt", ".html", ".md", ".json", ".csv", ".yaml", ".yml", ".js", ".vm")
MAX_FAILURE_LINES = 25
MAX_FAILURE_REPORTS = 8     # full reports for this many failing tests; all test names are listed
FRAMEWORK_FRAMES = ("jdk.internal", "java.lang.reflect", "junit.framework.TestCase.run", "junit.framework.TestResult",
                    "org.apache.tools.ant", "org.junit.runners", "org.junit.internal", "sun.reflect")

# Left out of the agent's copy of the checkout.
SKIP_DIRS = {".git", ".svn", ".hg", "target", "build", "bin", ".gradle", ".idea", ".settings", "release-notes"}
SKIP_FILE = re.compile(r"^(\.defects4j\.config|defects4j\.build\.properties|changes\.xml|release-notes.*|release_.*\.xml"
                       r"|RELEASE-NOTES.*|CHANGES(\.(txt|md))?|CHANGELOG.*|HISTORY.*|NEWS(\.txt)?|upgrade[-_]?to.*\.(xml|html|md|txt))$", re.IGNORECASE)

SYSTEM = """You analyse a failing test in a Java project and write specifications that will help another engineer \
repair the bug. You have read-only tools over the project's source tree (main code with Javadoc, tests, test \
resources){python}.
Rules:
- Use only what is in the repository and the failure report. Every fact must cite its source as path:line.
- When a fact can be computed (for example from the bytes of a test resource, or by evaluating an expression), \
compute it{compute} instead of guessing.
- Separate facts from inferences; say when something could not be confirmed.
- Do not write patches or code. Do state the intended behaviour, even where it differs from what the current code \
does or from how the current code is designed (for example which state must be kept, which settings must stay \
independent, what a method must return): that is a specification, not a fix, and it is what the engineer needs.
- The code under suspicion may contain the bug, so it is never evidence for what the intended behaviour is, in any \
phase. This covers the code on the failing path and every copy of the same logic (for example overloads or sibling \
methods applying the same check): it shows only what the program currently does. "Related code" as evidence means \
code outside the suspected logic that does a similar job. Comments, Javadoc and tests next to the suspected code \
remain evidence.
- Code never overrides documentation or tests: where code (including related code) conflicts with documentation or \
tests, follow the documentation and tests.
- A conclusion supported only by code (no documentation, comment or test supports it) must be marked in the \
specification as "supported by code only, low confidence"."""

PHASE = {
1: """Failure report:
{failure}

Phase 1 - diagnose. Explain why the failing test fails. Read the test and any helper or resource file it uses, then \
trace through the code it executes to the point where the actual behaviour departs from the expected one. Read the \
Javadoc of the methods on that path. Answer with:
(a) the expected behaviour and where it comes from;
(b) the execution path from the test to the departure;
(c) where and why the behaviour departs;
as numbered facts, each with its source. Mark anything you could not confirm.""",
2: """Phase 2 - audit. For each method on that path that is involved in the departure, compare side by side: what its \
Javadoc says, what its code does, what the failing test and other existing tests expect, and how related code in the \
same project handles the same situation (default values, null or empty values, related settings, other methods \
doing the same job). List every inconsistency you find, with sources. Where documentation conflicts with the tests \
or with facts you computed, say so explicitly; do not resolve it by copying the documentation. Also point out \
documentation that describes the current, failing behaviour.
When documentation conflicts with tests, settle it sentence by sentence: say exactly which sentence or statement the \
tests contradict and which ones they do not. Only a contradicted statement loses its authority; the other statements \
in the same documentation remain evidence, and later phases must keep their meaning (do not reword them to fit the \
resolution of the conflict).""",
3: """Phase 3 - interpretations. List the plausible interpretations of the intended behaviour that would make the \
failing test pass - at least two where more than one is conceivable, including ones that change how the current \
code is designed and not only ones that stay close to it. For each interpretation give:
- what behaviour it means for callers, and what state or internal behaviour it implies;
- the evidence for and against it (Javadoc, the failing test, other existing tests, related code in the project, \
facts you computed), with sources;
- its consequences for other existing tests and for documented behaviour (which would still hold, which would break).
Then choose the interpretation the evidence supports best, say how strong that support is, and what remains \
uncertain. Do not prefer an interpretation because it needs the smallest change to the current code; decide by the \
evidence. You must choose one; "uncertain" is not a choice. Weigh the evidence this way: the failing test is one \
instance of the intended behaviour, and the specific values it uses are not the rule itself; the mechanism in the \
code, related code doing the same job, and documentation show the general rule. Prefer the interpretation that states \
a general rule consistent with the test over one that only restates the test's values. Do not write code.""",
4: """Phase 4 - write the specification section in markdown, in exactly this structure:

### What the evidence shows
Numbered facts (with sources) that bear on the failure or on the chosen interpretation, including the \
inconsistencies from phase 2 and every piece of evidence for the chosen interpretation listed in phase 3 (do not \
drop evidence from earlier phases when condensing).

### Intended behaviour
The interpretation chosen in phase 3 in two or three sentences, the main evidence for it, and the alternatives it \
rules out (with the evidence against them).

### Code locations the intended behaviour covers
Every place in the code that the chosen interpretation concerns, not only the ones on the failing test's path: \
fields and their initial values, constructors, builders or factories that produce the same state, and other \
methods that do the same job (for example another method rendering or checking the same value). For each: path:line, \
what it currently does, and what the intended behaviour requires of it. A location that the failing test does not \
reach still belongs here if the interpretation concerns it.

### Class-level properties (optional)
Properties of a class that do not belong to one method, for example what a field must hold for every way an object \
can be created. Use the same yaml form with `class: <fully qualified class name>` instead of `method:`, and an \
`invariant:` list of `expr` / `checkable` entries.

Then, for at most 5 methods that are directly involved, one block each:

### <fully qualified method signature>
```yaml
method: <fully qualified method signature>
requires:            # optional, what callers must ensure at entry
- expr: ...
  checkable: false   # natural language is allowed
condition:           # optional, what holds after a normal return (ret = return value)
  expr: ...
  checkable: false
ensures:             # optional, list form of postconditions
- expr: ...
  checkable: false
signals:             # optional
- exception: <type>
  when: ...
  checkable: false
```
Test run:
- <clause>: violated by the failing test <id> (short reason) | holds on the failing test | not reached

Rules for this section:
- The clauses state the intended behaviour of the chosen interpretation. Write clauses at both levels where they \
help: what callers observe (return values, effects, behaviour across later calls), and the internal mechanism on \
the failing path (what state a method must keep or must not change, what a value must be at a point in the method).
- A clause may contradict what the current code does; that is expected where the code is wrong. Each clause must \
be supported by evidence other than the current code of the method it specifies: Javadoc, tests, related code, or \
computed facts. Do not write clauses that only restate what the current code does unless they matter for the failure.
- State general behaviour, not only the failing test's input values (computed facts about the test data may be \
cited as examples). Do not write a clause that only restates the test's inputs when phase 3 found a general rule; \
if you still could not separate two rules, state both, mark which one you chose and why.
- The limit of 5 applies to the method blocks only; the code-location list and class-level properties are not \
limited. Choose the methods whose clauses help most; do not spend blocks on methods whose clauses only restate the \
others. Do not write a patch or code. Keep YAML valid (quote values that contain ': ').""",
}

TOOLS = [
    {"type": "function", "name": "list_dir", "description": "List a directory of the source tree.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"type": "function", "name": "read_file", "description": "Read lines of a text file (1-based, inclusive, at most 400 lines).",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"}}, "required": ["path"]}},
    {"type": "function", "name": "search", "description": "Regex search over text files of the source tree; returns path:line: text (at most 60 hits).",
     "parameters": {"type": "object", "properties": {"regex": {"type": "string"},
                    "path": {"type": "string", "description": "subdirectory to search, default the whole tree"}}, "required": ["regex"]}},
]
PYTHON_TOOL = {"type": "function", "name": "run_python",
               "description": "Run a Python 3 script with the source tree root as working directory (30 s limit); returns stdout "
                              "and stderr. Use it to compute facts, e.g. read bytes of a test resource.",
               "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}


def failure_report(context: dict) -> str:
    """The failing tests and their failure reports (message and project frames of the stack trace) from Steps 1-2."""
    triggers = [t["trigger"] for t in context.get("tests", [])]
    reports = []
    for e in context.get("evidence", []):
        if e.get("kind") == "failure" or str(e.get("id", "")).startswith("failure:"):
            lines = [l for l in str(e.get("text", "")).split("\n") if not any(f in l for f in FRAMEWORK_FRAMES)]
            reports.append("\n".join(lines[:MAX_FAILURE_LINES]).rstrip())
    if len(reports) > MAX_FAILURE_REPORTS:
        reports = reports[:MAX_FAILURE_REPORTS] + ["(%d more failure reports omitted)" % (len(reports) - MAX_FAILURE_REPORTS)]
    if not reports:
        for t in context.get("tests", []):
            loc = t.get("failure_location") or {}
            if loc.get("message"):
                reports.append("--- {}\n{} (at {} line {})".format(t["trigger"], loc["message"], loc.get("method"), loc.get("line")))
    return "Failing tests: {}\n\n{}\n".format(", ".join(triggers), "\n\n".join(reports))


def mirror(workspace: Path, target: Path) -> dict:
    """Copy the checkout without version control, Defects4J metadata, build output and change logs."""
    copied, skipped = 0, []
    for dirpath, dirnames, filenames in os.walk(workspace):
        rel = Path(dirpath).relative_to(workspace)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if SKIP_FILE.match(name):
                skipped.append(str(rel / name))
                continue
            dest = target / rel / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(dirpath) / name, dest)
            copied += 1
    return {"copied": copied, "skipped": skipped}


class Tools:
    def __init__(self, root: Path, python: bool):
        self.root, self.python = root.resolve(), python

    def inside(self, path: str) -> Path:
        p = (self.root / str(path or ".").lstrip("/")).resolve()
        if p != self.root and self.root not in p.parents:
            raise ValueError("path outside the source tree")
        return p

    def run(self, name: str, args: dict) -> str:
        try:
            if name == "list_dir":
                p = self.inside(args.get("path", "."))
                return "\n".join(sorted(x.name + ("/" if x.is_dir() else "") for x in p.iterdir()))[:6000]
            if name == "read_file":
                lines = self.inside(args["path"]).read_text(encoding="utf-8", errors="replace").split("\n")
                s = max(1, int(args.get("start_line") or 1))
                e = min(len(lines), int(args.get("end_line") or s + 199), s + 399)
                return "\n".join("%d: %s" % (i, lines[i - 1]) for i in range(s, e + 1)) + "\n[%d lines in file]" % len(lines)
            if name == "search":
                rx, base, hits = re.compile(args["regex"]), self.inside(args.get("path") or "."), []
                for f in sorted(base.rglob("*")):
                    if f.is_file() and f.suffix in TEXT_SUFFIXES:
                        for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").split("\n"), 1):
                            if rx.search(line):
                                hits.append("%s:%d: %s" % (f.relative_to(self.root), i, line.strip()[:200]))
                                if len(hits) >= 60:
                                    return "\n".join(hits) + "\n[truncated]"
                return "\n".join(hits) or "no hits"
            if name == "run_python" and self.python:
                r = subprocess.run([sys.executable, "-I", "-c", args["code"]], cwd=self.root, capture_output=True, text=True,
                                   timeout=30, env={"PATH": "/usr/bin:/bin"})
                return ("stdout:\n" + r.stdout + ("\nstderr:\n" + r.stderr if r.stderr else ""))[:5000]
            return "unknown tool"
        except Exception as exc:
            return "error: %s" % exc


def respond(items: list, previous: str | None, system: str, tools: list | None, model: str) -> dict:
    """One Responses API call (keeps the model's reasoning while it uses function tools)."""
    body = {"model": model, "input": items, "instructions": system}
    if previous:
        body["previous_response_id"] = previous
    if tools:
        body["tools"] = tools
    request = urllib.request.Request(BASE_URL.rstrip("/") + "/responses", json.dumps(body).encode(),
                                     {"Authorization": "Bearer " + os.environ[KEY_ENV], "Content-Type": "application/json"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=900) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:1000]
            if exc.code == 400 or attempt == 4:
                raise RuntimeError("HTTP %s: %s" % (exc.code, detail))
        except Exception:
            if attempt == 4:
                raise
        time.sleep(15 * (attempt + 1))
    raise RuntimeError("unreachable")


def text_of(data: dict) -> str:
    return "".join(c.get("text", "") for o in data.get("output", []) if o.get("type") == "message"
                   for c in o.get("content", []) if c.get("type") == "output_text")


def run_agent(root: Path, failure: str, out: Path, model: str = MODEL, python: bool = False) -> dict:
    tools = Tools(root, python)
    specs = TOOLS + ([PYTHON_TOOL] if python else [])
    system = SYSTEM.format(python=" and a Python tool for computing facts from files" if python else "",
                           compute=" with run_python" if python else " from what you read")
    log, calls, usage, previous, answer = [], [], {"input_tokens": 0, "output_tokens": 0}, None, ""
    for phase in (1, 2, 3, 4):
        items = [{"role": "user", "content": PHASE[phase].format(failure=failure)}]
        for turn in range(MAX_TOOL_TURNS[phase] + 1):
            data = respond(items, previous, system, specs if turn < MAX_TOOL_TURNS[phase] else None, model)
            previous = data["id"]
            for k in usage:
                usage[k] += (data.get("usage") or {}).get(k, 0)
            log.append({"phase": phase, "input": items, "output": data.get("output")})
            fcalls = [o for o in data.get("output", []) if o.get("type") == "function_call"]
            if not fcalls:
                answer = text_of(data)
                break
            items = []
            for c in fcalls:
                args = json.loads(c.get("arguments") or "{}")
                result = tools.run(c["name"], args)
                calls.append({"phase": phase, "tool": c["name"], "args": args, "result_chars": len(result)})
                items.append({"type": "function_call_output", "call_id": c["call_id"], "output": result})
        (out / ("phase%d.md" % phase)).write_text(answer, encoding="utf-8")
    (out / "spec.md").write_text(answer, encoding="utf-8")
    save(out / "transcript.json", {"log": log, "calls": calls, "usage": usage})
    return {"tool_calls": len(calls), "usage": usage, "spec_chars": len(answer)}


def diagnose(bug: str, steps12: Path, workspaces: Path, output: Path, model: str = MODEL, python: bool = False) -> dict:
    context = json.loads((steps12 / bug / "context.json").read_text())
    workspace = workspaces / bug
    if not workspace.is_dir():
        raise FileNotFoundError("no checkout at %s" % workspace)
    out = output / bug
    out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="diagnose-") as tmp:
        root = Path(tmp) / bug
        copy = mirror(workspace, root)
        result = run_agent(root, failure_report(context), out, model, python)
    summary = {"bug_id": bug, "status": "OK" if result["spec_chars"] else "EMPTY", "model": model, "python_tool": python,
               "copied_files": copy["copied"], "left_out": copy["skipped"], "seconds": round(time.time() - started, 1), **result}
    save(out / "summary.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Step 3 (diagnosis-first): specification section written by a model agent")
    parser.add_argument("steps12", type=Path, help="directory with <bug>/context.json")
    parser.add_argument("bugs", nargs="+")
    parser.add_argument("--workspaces", type=Path, required=True, help="directory with <bug>/ buggy Defects4J checkouts")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--python", action="store_true", help="let the agent run Python in its copy (disposable machines only)")
    args = parser.parse_args(argv)
    for bug in args.bugs:
        try:
            result = diagnose(bug, args.steps12, args.workspaces, args.output, args.model, args.python)
        except Exception as exc:
            result = {"bug_id": bug, "status": "FAILED", "error": str(exc)[:1000]}
            save(args.output / bug / "summary.json", result)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
