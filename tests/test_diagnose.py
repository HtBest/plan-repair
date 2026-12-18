"""Diagnosis-first Step 3 (specrepair.diagnose) and its Step 5 configuration (diagnosed_specs)."""
import json

from specrepair import backend_inputs, diagnose
from specrepair.backend import build, prepare

CONTEXT = {
    "bug_id": "Shop-1",
    "methods": [{"method": "shop.Cart.total()", "file": "shop/Cart.java", "start_line": 22, "end_line": 28, "declaration": "public int total()",
                 "selection": {"rank": 1, "executed": True, "distance": 0, "reasons": ["failure location"]}}],
    "relationships": [],
    "tests": [{"trigger": "shop.CartTest::testTotal",
               "failure_location": {"method": "shop.CartTest.testTotal", "line": 12, "message": "expected:<900> but was:<1000>"}}],
    "evidence": [{"id": "failure:shop.CartTest::testTotal", "kind": "failure",
                  "text": "--- shop.CartTest::testTotal\njunit.framework.AssertionFailedError: expected:<900>\n"
                          "\tat shop.CartTest.testTotal(CartTest.java:12)\n\tat java.base/jdk.internal.reflect.X.invoke(X.java:1)\n"
                          "\tat org.junit.runners.ParentRunner.run(ParentRunner.java:1)"}],
}
SPEC_MD = """### What the evidence shows
1. The test expects 900 (`test/shop/CartTest.java:12`).

### Intended behaviour
The discount applies at the threshold.

### shop.Cart.total()
```yaml
method: shop.Cart.total()
ensures:
- expr: "ret applies the discount when the sum equals the threshold"
  checkable: false
```
"""


def test_failure_report_keeps_project_frames_only():
    text = diagnose.failure_report(CONTEXT)
    assert text.startswith("Failing tests: shop.CartTest::testTotal")
    assert "CartTest.java:12" in text and "jdk.internal" not in text and "org.junit.runners" not in text


def test_failure_report_falls_back_to_failure_location():
    text = diagnose.failure_report(dict(CONTEXT, evidence=[]))
    assert "expected:<900> but was:<1000>" in text and "line 12" in text


def test_mirror_leaves_out_metadata_history_and_change_logs(tmp_path):
    ws, copy = tmp_path / "ws", tmp_path / "copy"
    for rel in ["src/shop/Cart.java", "src/changes/changes.xml", "RELEASE-NOTES.txt", "defects4j.build.properties",
                ".defects4j.config", ".git/HEAD", "target/classes/shop/Cart.class", "src/site/xdoc/release_1_2.xml",
                "src/shop/changes/ChangeSet.java", "src/test/resources/data.bin", "release-notes/VERSION",
                "src/site/xdoc/upgradeto220.xml"]:
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text("x")
    result = diagnose.mirror(ws, copy)
    kept = sorted(str(p.relative_to(copy)).replace("\\", "/") for p in copy.rglob("*") if p.is_file())
    assert kept == ["src/shop/Cart.java", "src/shop/changes/ChangeSet.java", "src/test/resources/data.bin"]
    assert result["copied"] == 3 and len(result["skipped"]) == 6


def test_tools_stay_inside_the_copy_and_python_is_off_by_default(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "B.java").write_text("class B {\n  int x = 1;\n}\n")
    tools = diagnose.Tools(tmp_path, python=False)
    assert "2:   int x = 1;" in tools.run("read_file", {"path": "a/B.java"})
    assert "a/B.java:2:" in tools.run("search", {"regex": r"int x"}).replace("\\", "/")
    assert tools.run("read_file", {"path": "../outside.txt"}).startswith("error")
    assert tools.run("run_python", {"code": "print(1)"}) == "unknown tool"


def test_agent_runs_four_phases_and_writes_the_spec(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Cart.java").write_text("class Cart {}\n")
    calls = []

    def fake(items, previous, system, tools, model):
        calls.append({"items": items, "tools": bool(tools)})
        n = len(calls)
        if n == 1:   # phase 1 asks for one tool call first
            return {"id": "r1", "output": [{"type": "function_call", "call_id": "c1", "name": "read_file",
                                             "arguments": json.dumps({"path": "src/Cart.java"})}], "usage": {"input_tokens": 5, "output_tokens": 1}}
        text = SPEC_MD if n == 5 else "phase answer %d" % n
        return {"id": "r%d" % n, "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
                "usage": {"input_tokens": 5, "output_tokens": 1}}

    monkeypatch.setattr(diagnose, "respond", fake)
    out = tmp_path / "out"
    out.mkdir()
    result = diagnose.run_agent(tmp_path, "Failing tests: t", out)
    assert len(calls) == 5 and calls[1]["items"][0]["type"] == "function_call_output"
    assert "1: class Cart {}" in calls[1]["items"][0]["output"]
    assert "Phase 4" in calls[4]["items"][0]["content"] and "Code locations the intended behaviour covers" in calls[4]["items"][0]["content"]
    assert (out / "spec.md").read_text() == SPEC_MD and result["tool_calls"] == 1 and result["usage"]["input_tokens"] == 25


def test_backend_renders_the_diagnosed_section_with_dependencies():
    data = build(CONTEXT, [], backend_inputs.DIAGNOSED_SPECS, diagnosed=SPEC_MD)
    text = data["prompt_section"]
    assert not data["fallback"] and text.startswith("## Specifications of Related Methods")
    assert "### Intended behaviour" in text and "## Dependency Context" in text and "shop.Cart.total()" in text
    assert data["stats"]["methods_with_spec"] == 1 and data["stats"]["clauses"] == 1
    empty = build(CONTEXT, [], backend_inputs.DIAGNOSED_SPECS, diagnosed="  ")
    assert empty["fallback"] and empty["prompt_section"] == "" and empty["fallback_reason"] == "no diagnosed specification section"


def test_prepare_adds_diagnosed_specs_only_when_asked(tmp_path):
    steps12, step3, step4, out, diag = (tmp_path / d for d in ("s12", "s3", "s4", "out", "diag"))
    (steps12 / "Shop-1").mkdir(parents=True)
    (steps12 / "Shop-1" / "context.json").write_text(json.dumps(CONTEXT))
    (diag / "Shop-1").mkdir(parents=True)
    (diag / "Shop-1" / "spec.md").write_text(SPEC_MD, encoding="utf-8")
    assert "diagnosed_specs" not in prepare("Shop-1", steps12, step3, step4, out)
    result = prepare("Shop-1", steps12, step3, step4, out, diag)
    assert result["diagnosed_specs"]["fallback"] is False
    data = backend_inputs.load("Shop", 1, "diagnosed_specs", root=str(out))
    assert "### Intended behaviour" in data["prompt_section"]
    loaded = backend_inputs.spec_result(data, "Shop", 1)
    assert loaded["spec_final_verdict"] == "DIAGNOSED" and loaded["prompt_section"] == data["prompt_section"]
