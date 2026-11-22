"""Why Step 1 missed the buggy method, and why failing-test assertions gave no derived clause (diagnosis only).

  diagnose-selection.py STEPS12_DIR BUG [BUG ...]

Selection: where the method containing a ground-truth buggy line ranks among Step 1's candidates
(executed by the failing test? distance? spectrum score?). Derivation: for each failing test, every
assertion-like call and the first reason examples.py could not turn it into a clause. Ground truth is
read here for the diagnosis only, never by the pipeline.
"""
import importlib.util
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from specrepair import examples
from specrepair.source import SourceIndex, walk

spec = importlib.util.spec_from_file_location("evaluate_step4", Path(__file__).with_name("evaluate-step4.py"))


def truth_methods(bug, context):
    sys_argv, sys.argv = sys.argv, ["x", "x", "x"]
    try:
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception:
            pass
        return module.truth_methods(bug, context)
    finally:
        sys.argv = sys_argv


def why_not(index, test, node, selected):
    parts = examples._parts(test, node)
    if parts is None:
        return "not an assertion form handled (" + examples._text(test, node.child_by_field_name("name")) + ")"
    assertion, call, others = parts
    if call.type != "method_invocation":
        return "checked value is not a direct method call: " + call.type
    render = examples.Renderer(index, test, node.start_point.row + 1)
    called = examples._text(test, call.child_by_field_name("name"))
    receiver = call.child_by_field_name("object")
    if receiver is None:
        return "call without receiver (a test helper or inherited method): " + called
    if render.arguments(call.child_by_field_name("arguments")) is None:
        return "an argument is not a fixed value"
    names = [m for m in selected.values() if m.name == called]
    if not names:
        return called + " is not a selected method"
    found = examples.target(index, test, call, render, selected)
    if found is None:
        value = render(receiver)
        if value is None:
            return "receiver '" + examples._text(test, receiver) + "' is not a fixed value"
        return "receiver/argument cannot be compared (class without equals, or ambiguous overload)"
    values = [render(o) for o in others]
    if None in values:
        return "expected value is not a fixed value"
    if examples._result(assertion, values, found[0].return_type, index) is None:
        return "assertion does not fit the return type " + found[0].return_type
    return "derived"


for bug in sys.argv[2:]:
    d = Path(sys.argv[1]) / bug
    try:
        context = json.loads((d / "context.json").read_text())
        methods = json.loads((d / "methods.json").read_text())
    except OSError as exc:
        print(bug, "no Steps 1-2 output:", exc)
        continue
    roots = [str(Path(context["source"]["workspace"]) / r) for r in context["source"]["roots"]]
    index = SourceIndex(roots)
    truth = truth_methods(bug, context)
    selected = [s["method"] for s in methods["selected"]]
    ranked = [c["method"] for c in methods["candidates"]["top"]]
    print("==", bug, "| selected", len(selected), "of", methods["candidates"]["total"], "candidates")
    scores = {r["method"]: r for r in (methods.get("spectrum") or {}).get("top", [])}
    for t in sorted(truth):
        row = next((c for c in methods["candidates"]["top"] if c["method"] == t), None)
        where = ("selected" if t in selected else "rank " + str(ranked.index(t) + 1) if row else "not among the top 60 candidates")
        print("  truth", t.split("(")[0], "->", where, ("| distance %s executed %s value_flow %s" % (row["distance"], row["executed"], row["value_flow"]) if row else ""),
              ("| ochiai " + str(scores[t]["ochiai"]) if t in scores else ""))
    sel = {s: index.methods[s] for s in selected if s in index.methods}
    for test in context["tests"]:
        cls, _, name = test["trigger"].partition("::")
        found = [m for m in index.lookup(cls, name) if not m.parameters][:1]
        if not found:
            print("  test", test["trigger"], "source not found")
            continue
        reasons = []
        for node in walk(found[0].node):
            if node.type == "method_invocation" and examples._text(found[0], node.child_by_field_name("name")) in examples.ASSERTS:
                reasons.append(why_not(index, found[0], node, sel))
        throws = examples.derive_throws(index, found[0], sel)
        print("  test", name, "| assertions", len(reasons), "| expects exception" if test.get("expects_exception") else "",
              "| derived signals", len(throws))
        for reason in dict.fromkeys(reasons):
            print("    ", reasons.count(reason), "x", reason[:150])
        if not reasons:
            print("     no assertion call in the test method itself (helper or fail-only)")
