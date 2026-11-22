"""Step 3 without model requests: prompt assembly and answer conversion."""
import yaml

from specrepair.generate import _trace, dump, prompt, to_spec
from specrepair.spec import evidence_problems, problems

CONTEXT = {
    "bug_id": "Shop-1",
    "methods": [{"method": "shop.Cart.total()", "declaration": "int total()", "file": "shop/Cart.java",
                 "selection": {"reasons": ["failure location"]}, "evidence": {"code": "code:shop.Cart.total()", "doc": "doc:shop.Cart.total()"},
                 "callers": [], "callees": [], "dependencies": []}],
    "tests": [{"trigger": "shop.CartTest::t", "failure": "failure:shop.CartTest::t", "assertions": []}],
    "evidence": [{"id": "code:shop.Cart.total()", "kind": "code", "text": "int total() { return 0; }", "file": "shop/Cart.java", "start_line": 3,
                  "note": "Buggy implementation under repair: structural context, not a description of correct behaviour."},
                 {"id": "doc:shop.Cart.total()", "kind": "doc", "text": "/** @return the sum, never negative */", "file": "shop/Cart.java", "start_line": 2},
                 {"id": "failure:shop.CartTest::t", "kind": "failure", "text": "junit.framework.AssertionFailedError\n\tat shop.CartTest.t(CartTest.java:5)\n\tat org.apache.tools.ant.Main.run(Main.java:1)"}],
}


def test_prompt_labels_evidence_and_marks_code_as_structure():
    # The entry/exit request does not show the method's own body; the internal-conditions request does.
    assert "[code:" not in prompt(CONTEXT, CONTEXT["methods"][0]) and "Implementation: not shown" in prompt(CONTEXT, CONTEXT["methods"][0])
    text = prompt(CONTEXT, CONTEXT["methods"][0], implementation=True)
    assert "[doc:shop.Cart.total()] Documentation" in text
    assert "structural context, not a description of correct behaviour" in text
    assert text.index("[doc:") < text.index("[code:")
    assert "org.apache.tools.ant" not in text and "1 test-runner frames omitted" in text


def test_answer_becomes_spec_with_separate_evidence_mapping():
    answer = {"method": "shop.Cart.total()", "insufficient_evidence": None, "pre-ghost": "", "post-ghost": "",
              "requires": [{"expr": "this.items != null", "evidence": ["doc:shop.Cart.total()"], "rationale": "r"}],
              "condition": {"expr": "ret >= 0", "evidence": ["doc:shop.Cart.total()"], "rationale": "documented"},
              "signals": [], "internal-conditions": []}
    spec, links, why = to_spec(answer, "shop.Cart.total()")
    assert spec == {"method": "shop.Cart.total()", "requires": ["this.items != null"], "condition": "ret >= 0"}
    assert links == {"condition": ["doc:shop.Cart.total()"], "requires[1]": ["doc:shop.Cart.total()"]}
    assert problems(spec) == [] and evidence_problems(spec, links, CONTEXT) == []
    assert yaml.safe_load(dump([spec])) == spec


def test_insufficient_evidence_and_unknown_ids_are_reported():
    spec, links, _ = to_spec({"insufficient_evidence": "nothing documented", "insufficient_evidence_refs": ["code:shop.Cart.total()"]}, "shop.Cart.total()")
    assert spec == {"method": "shop.Cart.total()", "insufficient_evidence": "nothing documented"} and problems(spec) == []
    spec, links, _ = to_spec({"condition": {"expr": "ret >= 0", "evidence": ["doc:missing"]}}, "shop.Cart.total()")
    assert any("unknown evidence id" in p for p in evidence_problems(spec, links, CONTEXT))


def test_trace_keeps_project_frames():
    assert _trace("E\n\tat a.B.c(B.java:1)\n\tat junit.framework.TestCase.run(TestCase.java:1)") == "E\n\tat a.B.c(B.java:1)\n\t[1 test-runner frames omitted]"


def test_misquoted_evidence_ids_are_mapped_to_the_real_ones():
    from specrepair.generate import canonical
    context = {"evidence": [{"id": "assertion:a.BTest.t():41"}, {"id": "test:a.BTest.t()"}]}
    assert canonical("assertion:a.BTest::t():41", context) == "assertion:a.BTest.t():41"
    assert canonical("test:a.BTest::t", context) == "test:a.BTest.t()"
    assert canonical("doc:other", context) == "doc:other"
