"""Evaluate Step 3 specs against the developer fix (evaluation only; AI-assisted).

  evaluate-step3.py STEP3_DIR STEPS12_DIR BUG [BUG ...]  -> STEP3_DIR/step3-evaluation.json

For every generated clause of a method, a separate LLM call sees the clause,
the method's buggy code and the Defects4J developer patch, and judges:
  - correct: does the FIXED program satisfy the clause? (yes / no / unclear)
  - exposes_bug: would the BUGGY program violate it on some input? (yes / no / unclear)
  - describes_buggy_behaviour: does it codify what the buggy code does wrong? (yes / no)
The developer patch never reaches the pipeline; it is read here only.
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yaml

from specrepair.generate import ask
from specrepair.spec import clauses, load
from specrepair.tools import WORK, save

JUDGE = """You evaluate one clause of a generated method specification against the developer's bug fix.
You get the method's buggy implementation, the developer patch (diff from buggy to fixed program) and the clause.
Answer with a JSON object:
{"correct": "yes"|"no"|"unclear",          // does the FIXED program satisfy this clause for all inputs it covers?
 "exposes_bug": "yes"|"no"|"unclear",      // would the BUGGY program violate this clause on some input?
 "describes_buggy_behaviour": "yes"|"no",  // does the clause codify the buggy behaviour that the patch removes?
 "explanation": "one or two sentences"}
Judge the clause's meaning, not its wording. If the patch does not touch this method, the fixed and buggy versions of the
method are the same unless callees changed."""


def reverse(diff: str) -> str:
    """Defects4J patches go fixed -> buggy; flip them to buggy -> fixed."""
    out = []
    for line in diff.splitlines():
        if line.startswith("@@"):
            m = re.match(r"@@ -(\S+) \+(\S+) @@(.*)", line)
            out.append("@@ -" + m.group(2) + " +" + m.group(1) + " @@" + m.group(3) if m else line)
        elif line.startswith("---") or line.startswith("+++"):
            out.append(line)
        elif line.startswith("-"):
            out.append("+" + line[1:])
        elif line.startswith("+"):
            out.append("-" + line[1:])
        else:
            out.append(line)
    return "\n".join(out)


def patch(bug: str) -> str:
    project, number = bug.rsplit("-", 1)
    return reverse((WORK / "defects4j/framework/projects" / project / "patches" / (number + ".src.patch")).read_text(errors="replace"))


def judge(bug, method_code, diff, method, cid, clause):
    text = yaml.safe_dump({cid: clause}, sort_keys=False, allow_unicode=True, width=1000)
    user = ("METHOD: " + method + "\n\nBUGGY IMPLEMENTATION:\n" + method_code + "\n\nDEVELOPER PATCH (buggy -> fixed; '-' lines are buggy, '+' lines are the fix):\n" + diff[:12000] + "\n\nCLAUSE:\n" + text)
    raw, _ = ask([{"role": "system", "content": JUDGE}, {"role": "user", "content": user}])
    verdict = json.loads(raw)
    return {"bug": bug, "method": method, "clause": cid, "text": text.strip(), **verdict}


def main():
    step3, steps12, bugs = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]
    jobs, rows = [], []
    for bug in bugs:
        context = json.loads((steps12 / bug / "context.json").read_text())
        code = {e["id"]: e["text"] for e in context["evidence"]}
        diff = patch(bug)
        for spec in load((step3 / bug / "specs.yaml").read_text()):
            if "insufficient_evidence" in spec:
                continue
            method_code = code.get("code:" + spec["method"], "")
            for cid, _, clause in clauses(spec):
                jobs.append((bug, method_code, diff, spec["method"], cid, clause))
    with ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(lambda j: judge(*j), jobs))
    count = lambda key, value: sum(r.get(key) == value for r in rows)
    summary = {"clauses": len(rows), "correct_yes": count("correct", "yes"), "correct_no": count("correct", "no"),
               "correct_and_exposing": sum(r.get("correct") == "yes" and r.get("exposes_bug") == "yes" for r in rows), "describes_buggy_yes": count("describes_buggy_behaviour", "yes"),
               "bugs_with_exposing_clause": len({r["bug"] for r in rows if r.get("exposes_bug") == "yes" and r.get("correct") == "yes"}),
               "bugs": len(bugs), "note": "AI-assisted judgement against the Defects4J developer patch; evaluation only."}
    save(step3 / "step3-evaluation.json", {"summary": summary, "rows": rows})
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
