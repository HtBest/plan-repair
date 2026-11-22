"""Step 4: deterministic checks, the compile check in context, and filtering (no model requests)."""
from pathlib import Path
import shutil
import subprocess

import pytest

from specrepair.assess import answer_problems, feedback, filter_method, improves, locked_verdicts, merge, prompt, rejected
from specrepair.check import Javac, check_spec, declared, javac_errors, logic, names, render, truth
from specrepair.source import SourceIndex
from specrepair.spec import problems

FIXTURE = Path(__file__).parent / "fixtures/shop"
DOC = "doc:shop.Cart.total()"
CONTEXT = {
    "bug_id": "Shop-1",
    "methods": [{"method": "shop.Cart.total()", "declaration": "public int total()", "file": "shop/Cart.java",
                 "selection": {"reasons": ["failure location"]}, "evidence": {"code": "code:shop.Cart.total()", "doc": DOC},
                 "callers": [], "callees": [], "dependencies": []}],
    "tests": [],
    "evidence": [{"id": "code:shop.Cart.total()", "kind": "code", "text": "public int total() { ... }", "file": "shop/Cart.java", "start_line": 22},
                 {"id": DOC, "kind": "doc", "text": "/** @return the sum of discounted item prices */", "file": "shop/Cart.java", "start_line": 18}],
}


def links(spec):
    from specrepair.spec import clauses
    return {cid: [DOC] for cid, _, _ in clauses(spec)}


def test_truth_flags_obvious_tautologies_and_contradictions():
    assert truth("true")[0] is True and truth("s.equals(s)")[0] is True and truth("a || !a")[0] is True
    assert truth("x != null && x == null")[0] is False and truth("false")[0] is False
    assert truth("ret >= 0")[0] is None and truth("a || b")[0] is None
    assert truth("x != x")[0] is None          # the NaN test for doubles
    assert truth("x > 5 && x < 3")[0] is False and truth("x == 1 && x == 2")[0] is False and truth("3 > n && n >= 3")[0] is False
    assert truth("ret >= 0 && ret <= 10")[0] is None and truth("a.size() > 0 && b.size() < 0")[0] is None


def test_ranges_across_clauses():
    location = {"file": "A.java", "method": "A.f(int)", "anchor": "x.y()", "position": "before"}
    spec = {"method": "A.f(int)", "requires": ["n > 5", "n < 3", "m > 0"],
            "internal-conditions": [{"location": location, "when": "i > 10", "condition": "i < 5"},
                                    {"location": location, "when": "i > 10", "condition": "i > 5"}]}
    found = logic(spec)
    assert "contradicts requires[2]" in found["requires[1]"]["problems"][0] and found["requires[3]"]["status"] == "pass"
    assert found["internal[1]"]["problems"][0].startswith("contradiction: when excludes the condition")
    assert found["internal[2]"]["status"] == "pass"


def test_logic_per_clause():
    location = {"file": "A.java", "method": "A.f(int)", "anchor": "x.y()", "position": "before"}
    spec = {"method": "A.f(int)", "requires": ["n > 0", "n <= 0"], "condition": "true",
            "internal-conditions": [{"location": location, "when": "x != null && n > 0", "condition": "x != null"},
                                    {"location": location, "when": "a || x != null && n > 0", "condition": "x != null"}]}
    found = logic(spec)
    assert found["requires[1]"]["status"] == "fail" and "contradicts requires[2]" in found["requires[1]"]["problems"][0]
    assert found["condition"]["problems"] == ["tautology: always true"]
    assert found["internal[1]"]["problems"] == ["tautology: when already implies the condition"]
    assert found["internal[2]"]["status"] == "pass"


def test_names_and_declared():
    assert names("this.items.size() + other.count > Math.max(a, 1)") == {"other", "Math", "a"}
    assert declared("int oldSize = this.items.size();\nObject a = ret, b = null;") == {"oldSize", "a", "b"}


def test_deterministic_checks_without_javac():
    spec = {"method": "shop.Cart.total()", "post-ghost": "int after = ret;",
            "requires": ["ret > 0", "this.items != null", "after > 0"], "condition": "true",
            "signals": [{"exception": "java.lang.IllegalStateException", "when": "this.items.add(null)"}]}
    result = check_spec(spec, links(spec), CONTEXT, None, "no checkout in this test")["clauses"]
    assert result["requires[1]"]["status"] == "fail" and "post-state ret" in result["requires[1]"]["checks"]["state"]["problems"][0]
    assert result["requires[3]"]["checks"]["state"]["status"] == "fail"
    assert result["requires[2]"]["status"] == "unknown"
    assert "no checkout in this test" in result["requires[2]"]["checks"]["context"]["problems"][0]
    assert result["condition"]["checks"]["logic"]["status"] == "fail"
    assert result["signals[1]"]["warnings"] and result["signals[1]"]["status"] == "unknown"


def test_impure_unparsable_and_natural_language_clauses():
    spec = {"method": "shop.Cart.total()", "requires": ["n++ > 0", "ret >"],
            "condition": {"expr": "ret is the documented sum", "checkable": False}}
    result = check_spec(spec, links(spec), CONTEXT, None)["clauses"]
    assert result["requires[1]"]["checks"]["purity"]["status"] == "fail"
    assert result["requires[2]"]["checks"]["syntax"]["status"] == "fail"
    assert result["condition"]["status"] == "skipped"


def test_filtering_keeps_supported_clauses_and_renumbers():
    spec = {"method": "shop.Cart.total()", "pre-ghost": "int before = this.items.size();",
            "requires": ["this.items != null", "this.pricing != null"], "condition": "ret >= before",
            "signals": [{"exception": "java.lang.IllegalArgumentException", "when": "ret < 0"}]}
    verdicts = {"requires[1]": {"id": "requires[1]", "verdict": "insufficient_evidence", "explanation": "nothing says so"},
                "requires[2]": {"id": "requires[2]", "verdict": "supported", "evidence": [DOC]},
                "condition": {"id": "condition", "verdict": "supported", "revision": {"expr": "ret >= 0", "evidence": [DOC]}},
                "signals[1]": {"id": "signals[1]", "verdict": "supported"}}
    record = filter_method(CONTEXT, spec, links(spec), None, "test", "none", False, {"verdicts": verdicts})
    decisions = {row["id"]: row["decision"] for row in record["clauses"]}
    assert decisions == {"requires[1]": "unresolved", "requires[2]": "kept", "condition": "kept", "signals[1]": "rejected"}
    assert record["filtered"] == {"method": "shop.Cart.total()", "requires": ["this.pricing != null"], "condition": "ret >= 0"}
    assert record["filtered_evidence"] == {"requires[1]": [DOC], "condition": [DOC]}
    assert {row["id"]: row["filtered_id"] for row in record["clauses"]}["requires[2]"] == "requires[1]"
    assert record["filtered_problems"] == [] and problems(record["filtered"]) == []
    strict = filter_method(CONTEXT, spec, links(spec), None, "test", "none", True, {"verdicts": verdicts})
    assert strict["status"] == "NO_CLAUSE_KEPT"


def test_empty_revisions_change_nothing_and_string_evidence_is_one_id():
    spec = {"method": "shop.Cart.total()", "condition": "ret >= 0",
            "signals": [{"exception": "java.lang.IllegalStateException", "when": "this.items == null"}]}
    verdicts = {"condition": {"id": "condition", "verdict": "supported", "revision": {}},
                "signals[1]": {"id": "signals[1]", "verdict": "supported", "revision": {"when": "this.pricing == null", "evidence": DOC}}}
    record = filter_method(CONTEXT, spec, links(spec), None, "test", "none", False, {"verdicts": verdicts})
    assert [row["decision"] for row in record["clauses"]] == ["kept", "kept"]
    assert record["filtered"]["condition"] == "ret >= 0"
    assert record["filtered"]["signals"] == [{"exception": "java.lang.IllegalStateException", "when": "this.pricing == null"}]
    assert record["filtered_evidence"]["signals[1]"] == [DOC]


def test_ghosts_are_kept_only_when_a_kept_clause_uses_them():
    spec = {"method": "shop.Cart.total()", "pre-ghost": "int before = this.items.size();", "condition": "ret >= before"}
    record = filter_method(CONTEXT, spec, links(spec), None, "test", "none", False,
                           {"verdicts": {"condition": {"id": "condition", "verdict": "supported"}}})
    assert record["filtered"]["pre-ghost"] == "int before = this.items.size();"


def test_rejected_clauses_are_fed_back_and_kept_ones_locked():
    spec = {"method": "shop.Cart.total()", "pre-ghost": "int before = this.items.size();",
            "requires": ["this.pricing != null", "this.items != null"], "condition": "ret >= before"}
    verdicts = {"requires[1]": {"id": "requires[1]", "verdict": "supported", "evidence": [DOC]},
                "requires[2]": {"id": "requires[2]", "verdict": "contradicted", "explanation": "items may be null",
                                "aspects": {"null_check": "problem"}},
                "condition": {"id": "condition", "verdict": "insufficient_evidence"}}
    record = filter_method(CONTEXT, spec, links(spec), None, "test", "none", False, {"verdicts": verdicts})
    assert [row["id"] for row in rejected(record)] == ["requires[2]"]
    text = feedback(record)
    assert "this.pricing != null" in text and "items may be null" in text and "null_check" in text
    assert "ret >= before" not in text          # insufficient evidence is not retried
    assert locked_verdicts(record) == {"requires[1]": {"id": "requires[1]", "verdict": "supported", "aspects": None,
                                                       "explanation": None, "evidence": [DOC], "revision": None}}
    base = {"method": "shop.Cart.total()", "pre-ghost": "int before = this.items.size();",
            "requires": ["this.pricing != null"], "condition": "ret >= before"}
    new = {"method": "shop.Cart.total()", "pre-ghost": "int before = 0; int n = this.items.size();",
           "requires": ["this.items.size() >= n"], "condition": "ret >= n"}
    merged, merged_links, locked, notes = merge(base, {"requires[1]": [DOC], "condition": [DOC]}, new,
                                                {"requires[1]": ["code:shop.Cart.total()"], "condition": [DOC]})
    assert merged["requires"] == ["this.pricing != null", "this.items.size() >= n"] and merged["condition"] == "ret >= before"
    assert merged["pre-ghost"] == "int before = this.items.size();\nint n = this.items.size();"
    assert locked == {"requires[1]", "condition"} and len(notes) == 2
    assert merged_links == {"requires[1]": [DOC], "requires[2]": ["code:shop.Cart.total()"], "condition": [DOC]}


def test_a_round_is_accepted_only_when_it_keeps_locked_clauses_and_adds_one():
    old = {"clauses": [{"decision": "kept"}, {"decision": "rejected"}]}
    better = {"clauses": [{"decision": "kept", "locked": True}, {"decision": "kept", "locked": False}]}
    lost = {"clauses": [{"decision": "rejected", "locked": True}, {"decision": "kept", "locked": False}, {"decision": "kept"}]}
    same = {"clauses": [{"decision": "kept", "locked": True}, {"decision": "rejected", "locked": False}]}
    assert improves(old, better) and not improves(old, lost) and not improves(old, same)


def test_assessor_answers_are_validated_and_prompt_shows_checks():
    assert answer_problems({"clauses": [{"id": "condition", "verdict": "fine"}]}, ["condition", "requires[1]"]) == [
        "condition: verdict must be one of supported, contradicted, insufficient_evidence", "missing verdict for requires[1]"]
    spec = {"method": "shop.Cart.total()", "condition": "ret >= 0"}
    det = check_spec(spec, links(spec), CONTEXT, None, "no checkout")
    text = prompt(CONTEXT, spec, links(spec), det)
    assert "CLAUSE condition (condition, evaluated at normal return" in text and "context unknown" in text and "[" + DOC + "]" in text


def test_entry_exit_clauses_are_assessed_without_the_code_under_repair(monkeypatch):
    import json
    import re
    from specrepair import assess
    location = {"file": "shop/Cart.java", "method": "shop.Cart.total()", "anchor": "return sum;", "position": "before"}
    spec = {"method": "shop.Cart.total()", "condition": "ret >= 0", "internal-conditions": [{"location": location, "when": "true", "condition": "sum >= 0"}]}
    det = check_spec(spec, links(spec), CONTEXT, None, "no checkout")
    entry_exit = prompt(CONTEXT, spec, {"condition": ["code:shop.Cart.total()"]}, det, others=frozenset({"internal[1]"}), implementation=False)
    assert "public int total() { ... }" not in entry_exit and "Implementation: not shown" in entry_exit
    assert "CLAUSE internal[1] (internal-conditions, assessed separately; context only" in entry_exit
    assert "public int total() { ... }" in prompt(CONTEXT, spec, links(spec), det, others=frozenset({"condition"}))
    # A contradicted verdict citing only the implementation is sent back, and downgraded if it stays that way.
    only_code = {"clauses": [{"id": "condition", "verdict": "contradicted", "evidence": ["code:shop.Cart.total()"]}]}
    assert "not only the implementation under repair" in answer_problems(only_code, ["condition"], CONTEXT, "code:shop.Cart.total()")[0]
    assert answer_problems({"clauses": [{"id": "condition", "verdict": "contradicted", "evidence": [DOC]}]}, ["condition"], CONTEXT, "code:shop.Cart.total()") == []

    def ask(messages, model):
        ids = re.search(r"Assess every clause \((.*)\)\. Answer", messages[1]["content"]).group(1).split(", ")
        return json.dumps({"clauses": [{"id": cid, "verdict": "contradicted", "evidence": ["code:shop.Cart.total()"], "revision": None} for cid in ids]}), {}
    monkeypatch.setattr(assess, "ask", ask)
    result = assess.assess_method(CONTEXT, spec, links(spec), det, "test-model")
    assert len(result["log"]["conversations"]) == 2 and [c["implementation_shown"] for c in result["log"]["conversations"]] == [False, True]
    assert {cid: v["verdict"] for cid, v in result["verdicts"].items()} == {"condition": "insufficient_evidence", "internal[1]": "insufficient_evidence"}
    assert assess.decide({"status": "pass", "checks": {}}, result["verdicts"]["condition"], False)[1].startswith("assessor: contradicted without evidence")


def test_signals_resting_on_a_failing_test_that_expects_a_result_fail():
    context = dict(CONTEXT, tests=[{"trigger": "shop.CartTest::testThresholdIsInclusive", "failure": "failure:shop.CartTest::testThresholdIsInclusive",
                                    "assertions": ["assertion:shop.CartTest.testThresholdIsInclusive():12"], "expects_exception": False}])
    spec = {"method": "shop.Cart.total()", "signals": [{"exception": "java.lang.IllegalStateException", "when": "items.isEmpty()"}]}
    det = check_spec(spec, {"signals[1]": ["assertion:shop.CartTest.testThresholdIsInclusive():12"]}, context, None, "no checkout")
    assert det["clauses"]["signals[1]"]["status"] == "fail" and "expects a normal result" in det["clauses"]["signals[1]"]["checks"]["tests"]["problems"][0]
    assert check_spec(spec, {"signals[1]": [DOC]}, context, None, "no checkout")["clauses"]["signals[1]"]["checks"]["tests"]["status"] == "pass"


def test_duplicates_fail_and_mixed_precedence_warns():
    spec = {"method": "shop.Cart.total()", "signals": [{"exception": "java.lang.IllegalStateException", "when": "items.isEmpty()"},
                                                       {"exception": "java.lang.IllegalStateException", "when": "items.isEmpty()"}],
            "condition": "ret == 0 && items.isEmpty() || ret > 0"}
    result = check_spec(spec, None, None, None, "no checkout")["clauses"]
    assert result["signals[2]"]["checks"]["format"]["problems"] == ["duplicate of signals[1]"] and result["signals[1]"]["checks"]["format"]["status"] == "pass"
    assert any("mixes && and ||" in w for w in result["condition"]["warnings"])
    assert not check_spec({"method": "m", "condition": "(a && b) || c"}, None, None, None, "x")["clauses"]["condition"]["warnings"]


def test_an_inherited_contract_does_not_outweigh_the_failing_test(monkeypatch):
    import json
    from specrepair import assess
    parent = "doc:shop.Pricing.total()"
    context = dict(CONTEXT, methods=[dict(CONTEXT["methods"][0], overrides=[{"method": "shop.Pricing.total()", "evidence": parent}])],
                   tests=[{"trigger": "shop.CartTest::t", "failure": "failure:shop.CartTest::t"}],
                   evidence=CONTEXT["evidence"] + [{"id": parent, "kind": "doc", "text": "/** @throws X if empty */"},
                                                   {"id": "failure:shop.CartTest::t", "kind": "failure", "text": "expected:<0>"}])
    spec = {"method": "shop.Cart.total()", "condition": "ret == 0"}
    det = check_spec(spec, None, None, None, "no checkout")
    monkeypatch.setattr(assess, "ask", lambda messages, model: (json.dumps({"clauses": [
        {"id": "condition", "verdict": "contradicted", "evidence": [parent], "revision": None}]}), {}))
    on_test = assess.assess_method(context, spec, {"condition": ["failure:shop.CartTest::t"]}, det, "m")["verdicts"]["condition"]
    assert on_test["verdict"] == "insufficient_evidence" and on_test["downgraded"].startswith("contradicted only by an inherited contract")
    on_doc = assess.assess_method(context, spec, {"condition": [DOC]}, det, "m")["verdicts"]["condition"]
    assert on_doc["verdict"] == "contradicted"


def test_a_target_method_that_abstains_is_asked_once_for_the_test_expectation(monkeypatch):
    import json
    from specrepair import generate
    method = dict(CONTEXT["methods"][0], selection={"reasons": ["failure location"], "executed": True, "rank": 1})
    context = dict(CONTEXT, methods=[method], tests=[{"trigger": "shop.CartTest::t", "expectation": {
        "assertion": "assertEquals(900, cart.total())", "line": 12, "required": "900", "computed": "cart.total()", "swapped": False}}])
    answers = [{"method": "shop.Cart.total()", "insufficient_evidence": "no documentation", "insufficient_evidence_refs": [DOC]},
               {"method": "shop.Cart.total()", "insufficient_evidence": None, "condition": {"expr": "ret == 900", "evidence": [DOC]}},
               {"internal-conditions": []}]
    asked = []
    monkeypatch.setattr(generate, "ask", lambda messages, model: (asked.append(messages[-1]["content"]) or json.dumps(answers[len(asked) - 1]), {}))
    result = generate.generate_method(context, method, "m")
    # (the third request asks for internal conditions with the implementation)
    assert len(asked) == 3 and "The test requires `900`" in asked[1] and result["spec"]["condition"] == "ret == 900"
    assert result["log"]["attempts"][0]["insisted"] is True
    # Not a target (not executed) and undocumented: the abstention stands.
    asked.clear()
    plain = dict(method, selection={"reasons": [], "executed": False, "rank": 1}, evidence={"code": "code:shop.Cart.total()"})
    answers[1] = {"internal-conditions": []}
    assert "insufficient_evidence" in generate.generate_method(dict(context, methods=[plain]), plain, "m")["spec"] and len(asked) == 2


def test_render_and_javac_output():
    text, tags = render("a\nb\n", [(2, 0, 0, [("X", "t")])])
    assert text == "a\n\nX\nb\n" and tags == {3: "t"}
    output = ("/w/Cart.java:12: error: cannot find symbol\n        boolean x = (this.missing > 0);\n                    ^\n"
              "  symbol: variable missing\n  location: class Cart\n1 error\n")
    assert javac_errors(output) == [(12, "cannot find symbol; symbol: variable missing; location: class Cart")]


@pytest.fixture(scope="module")
def javac(tmp_path_factory):
    tool = shutil.which("javac")
    if tool is None:
        pytest.skip("javac not available")
    root = tmp_path_factory.mktemp("check")
    subprocess.run([tool, "-d", str(root / "classes")] + sorted(str(p) for p in (FIXTURE / "src").rglob("*.java")), check=True)
    return Javac(tool, [str(root / "classes")], SourceIndex([str(FIXTURE / "src")]), root / "work")


def test_entry_and_exit_clauses_compile_in_context(javac):
    spec = {"method": "shop.Cart.total()", "pre-ghost": "int before = items.size();",
            "requires": ["this.items != null", "this.missing > 0"], "condition": "ret >= 0 && before >= 0",
            "signals": [{"exception": "java.lang.IllegalStateException", "when": "pricing"}]}
    result = check_spec(spec, None, None, javac)["clauses"]
    # requires[2] and signals[1] fail on their own; the others are confirmed by a compile without them.
    assert result["requires[1]"]["status"] == "pass" and result["condition"]["status"] == "pass"
    assert result["requires[2]"]["status"] == "fail" and "cannot find symbol" in result["requires[2]"]["checks"]["context"]["problems"][0]
    assert result["signals[1]"]["status"] == "fail" and "incompatible types" in result["signals[1]"]["checks"]["context"]["problems"][0]


def test_internal_conditions_compile_at_their_anchor(javac):
    method = "shop.Discount.price(shop.Cart.Item)"
    location = lambda anchor, position: {"file": "shop/Discount.java", "method": method, "anchor": anchor, "position": position}
    spec = {"method": method, "internal-conditions": [
        {"location": location("return cents - cents / 10;", "before"), "when": "true", "condition": "cents >= 1000"},
        # A bound name may repeat a local: binds get their own variables.
        {"location": location("item.cents()", "after"), "binds": {"cents": "item.cents()"}, "when": "true", "condition": "cents == item.cents()"},
        {"location": location("cents > 1000", "before"), "when": "true", "condition": "undefinedName > 0"},
        {"location": location("no such code", "before"), "when": "true", "condition": "cents > 0"}]}
    result = check_spec(spec, None, None, javac)["clauses"]
    assert [result["internal[%d]" % i]["status"] for i in range(1, 5)] == ["pass", "pass", "fail", "fail"]
    assert "does not occur" in result["internal[4]"]["checks"]["context"]["problems"][0]
    # An unknown name: the names visible at the anchor come first, for the next round.
    assert result["internal[3]"]["checks"]["context"]["problems"][0].startswith("visible at the anchor: item, cents (plus fields")


def test_short_location_method_names_resolve_to_the_full_signature(javac):
    full = "shop.Discount.price(shop.Cart.Item)"
    assert javac.resolve("price", "shop/Discount.java") == javac.resolve("Discount.price(Item)") == full
    assert javac.resolve("price") == "price"          # also shop.Pricing.price: ambiguous, left as given
    assert javac.resolve("noSuchMethod") == "noSuchMethod"
    spec = {"method": "shop.Discount.price(shop.Cart.Item)", "internal-conditions": [
        {"location": {"file": "shop/Discount.java", "method": "price", "anchor": "return cents - cents / 10;", "position": "before"},
         "when": "true", "condition": "cents >= 1000"}]}
    assert check_spec(spec, None, None, javac)["clauses"]["internal[1]"]["status"] == "pass"
    assert spec["internal-conditions"][0]["location"]["method"] == full
