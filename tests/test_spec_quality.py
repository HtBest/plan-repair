"""Spec quality rules: false 'exposes' outcomes, test-derived clauses, unconfirmed clauses, constructors, spectrum."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from specrepair.assess import attach_runtime, clause_status, decide, runtime_conflict
from specrepair.backend import render_specs
from specrepair.check import Javac, check_spec
from specrepair.defects4j import Checkout
from specrepair.examples import derive, to_clauses
from specrepair.runtime import JUNIT, check_runtime, outcomes, spectrum
from specrepair.source import SourceIndex
from specrepair.spec import clauses, problems

FIXTURE = Path(__file__).parent / "fixtures/shop"
TRIGGER = "shop.CartTest::testThresholdIsInclusive"
EXTRA = {
    "src/shop/Tax.java": """package shop;

/** Tax helpers. */
public class Tax {
    /** @return the tax on cents: one tenth, rounded down */
    public static int tax(int cents) { return cents / 10; }
    /** Always fails: tax tables are not loaded. */
    public static int table() { throw new IllegalStateException("no tables"); }
    /** @throws IllegalArgumentException if percent is negative */
    public static int rate(int percent) { if (percent < 0) throw new IllegalArgumentException(); return percent; }
}
""",
    "src/shop/Money.java": """package shop;

public class Money {
    private final int cents;
    public Money(int cents) { this.cents = cents; }
    public int twice() { return 2 * cents; }
    public boolean equals(Object o) { return o instanceof Money && ((Money) o).cents == cents; }
    public int hashCode() { return cents; }
}
""",
    "test/shop/TaxTest.java": """package shop;

import junit.framework.TestCase;

public class TaxTest extends TestCase {
    private Money money;
    protected void setUp() { money = new Money(7); }
    public void testTax() { assertEquals(100, Tax.tax(1000)); }
    public void testTwice() {
        Money m = new Money(5);
        assertEquals("doubles", 10, m.twice());
    }
    public void testField() { assertEquals(14, money.twice()); }
    public void testStored() {
        int t = Tax.tax(Integer.valueOf(50));
        assertEquals(Math.max(5, 0), t);
    }
    public void testNegative() {
        try { Tax.rate(-5); fail("negative"); } catch (IllegalArgumentException e) { }
    }
    public void testChanged() {
        int c = 3;
        c++;
        assertEquals(1, Tax.tax(c));
    }
}
""",
}


def workspace(root: Path) -> Path:
    shutil.copytree(FIXTURE, root)
    for name, text in EXTRA.items():
        (root / name).write_text(text)
    return root


# --- outcomes and rules (no javac) ------------------------------------------------------------

def test_a_clause_that_never_holds_does_not_expose_the_failure():
    status = {TRIGGER: "fail", "shop.CartTest::testNullItem": "pass"}
    counts = [(TRIGGER, 0, 0, 1, 0), (TRIGGER, 1, 2, 1, 0), ("shop.CartTest::testNullItem", 1, 3, 0, 0)]
    found, _ = outcomes([(0, "condition"), (0, "ensures[1]")], status, counts, [TRIGGER])
    assert found[(0, "condition")]["outcome"] == "never_held"
    assert found[(0, "ensures[1]")]["outcome"] == "exposes"
    assert (found[(0, "ensures[1]")]["holds_failing"], found[(0, "ensures[1]")]["holds_passing"]) == (2, 3)


def test_requires_and_signals_violated_by_the_failing_test_are_rejected():
    exposes = {"outcome": "exposes", "violated_failing": [TRIGGER], "violated_passing": [], "holds": 3, "tests": 2}
    context = {"tests": [{"trigger": TRIGGER, "expects_exception": False}]}
    assert "legitimate input" in runtime_conflict("requires", exposes, context)
    assert "expects a normal result" in runtime_conflict("signals", exposes, context)
    assert runtime_conflict("signals", exposes, {"tests": [{"trigger": TRIGGER, "expects_exception": True}]}) == ""
    assert runtime_conflict("condition", exposes, context) == ""
    spec = {"method": "shop.Cart.total()", "requires": ["this.items.size() > 5"], "condition": "ret >= 0"}
    dets = [check_spec(spec, None, None, None, "no checkout")]
    attach_runtime(dets, {(0, "requires[1]"): dict(exposes), (0, "condition"): dict(exposes)}, [spec], context)
    assert decide(dets[0]["clauses"]["requires[1]"], {"verdict": "supported"}, False)[0] == "rejected"
    assert decide(dets[0]["clauses"]["condition"], {"verdict": "contradicted"}, False)[0] == "kept"


def test_signals_when_true_needs_a_method_that_always_throws():
    code = lambda sig, body: {"methods": [{"method": sig, "evidence": {"code": "code:" + sig}}],
                              "evidence": [{"id": "code:" + sig, "kind": "code", "text": body}]}
    spec = {"method": "shop.Cart.total()", "signals": [{"exception": "java.lang.IllegalStateException", "when": "true"}]}
    normal = check_spec(spec, None, code("shop.Cart.total()", "public int total() { int sum = 0; return sum; }"), None, "x")
    assert normal["clauses"]["signals[1]"]["status"] == "fail" and "always true" in normal["clauses"]["signals[1]"]["checks"]["logic"]["problems"][0]
    throwing = check_spec(spec, None, code("shop.Cart.total()", "public int total() {\n  // never\n  throw new IllegalStateException(); }"), None, "x")
    assert throwing["clauses"]["signals[1]"]["checks"]["logic"]["status"] == "pass"


def test_unconfirmed_and_derived_clauses_are_kept_and_marked():
    det = {"status": "pass", "checks": {}, "runtime": {"outcome": "holds", "tests": 4, "holds_passing": 3}}
    kept = decide(det, {"verdict": "insufficient_evidence"}, False)
    assert kept[0] == "kept" and kept[1].startswith("unconfirmed")
    assert decide(dict(det, runtime={"outcome": "not_reached"}), {"verdict": "insufficient_evidence"}, False)[0] == "unresolved"
    # Held only on the failing test: may describe the bug, not kept.
    assert decide(dict(det, runtime={"outcome": "holds", "tests": 1, "holds_passing": 0}), {"verdict": "insufficient_evidence"}, False)[0] == "unresolved"
    assert decide(dict(det, runtime={"outcome": "not_reached"}), None, False, "T::t line 3: assertEquals(1, f(2))")[0] == "kept"
    assert decide({"status": "fail", "checks": {"context": {"status": "fail", "problems": ["x"]}}}, None, False, "T::t")[0] == "rejected"
    row = {"clause": {"expr": "!fromTest1 || ret == 1", "from-test": "T::t line 3"}, "reason": "restates",
           "deterministic": {"runtime": {"outcome": "exposes", "tests": 1, "violated_failing": ["T::t"]}}}
    assert clause_status(row) == {"runtime": "exposes", "tests": 1, "violated_by": ["T::t"], "from_test": "T::t line 3"}
    spec = {"method": "m.A.f(int)", "condition": "ret > 0", "ensures": [{"expr": "!fromTest1 || ret == 1", "from-test": "T::t line 3"}]}
    assert not problems(spec) and [c for c, _, _ in clauses(spec)] == ["condition", "ensures[1]"]
    text = render_specs([spec], {"methods": []}, True, {"m.A.f(int)": {"condition": {"runtime": "holds", "tests": 2, "unconfirmed": True},
                                                                      "ensures[1]": clause_status(row)}})
    assert "- condition: held on 2 tests; unconfirmed by the evidence review" in text
    assert "- ensures[1]: violated by the failing test T::t" in text


# --- derived clauses (tree-sitter only) -------------------------------------------------------

def test_assertions_become_clauses_of_the_called_method(tmp_path):
    ws = workspace(tmp_path / "ws")
    index = SourceIndex([str(ws / "src"), str(ws / "test")])
    rows = derive(index, ["shop.Tax.tax(int)", "shop.Money.twice()", "shop.Tax.rate(int)"],
                  [("shop.TaxTest::testTax", True), ("shop.TaxTest::testTwice", False), ("shop.TaxTest::testChanged", False),
                   ("shop.TaxTest::testField", False), ("shop.TaxTest::testNegative", False), ("shop.TaxTest::testStored", False)])
    # The second: the result stored in a local first, and static calls as fixed values.
    assert [(r["guard"], r["post"], r["failing"]) for r in rows["shop.Tax.tax(int)"]] == [
        ("cents == (1000)", "ret == (100)", True), ("cents == (Integer.valueOf(50))", "ret == (Math.max(5, 0))", False)]
    # A local initialized once, and a field set up in setUp.
    assert [(r["guard"], r["post"]) for r in rows["shop.Money.twice()"]] == [("this.equals((new shop.Money(5)))", "ret == (10)"),
                                                                             ("this.equals((new shop.Money(7)))", "ret == (14)")]
    # try { call; fail(); } catch (X e): the call must throw X.
    assert [(r["kind"], r["guard"], r["exception"]) for r in rows["shop.Tax.rate(int)"]] == [("signals", "percent == (-5)", "java.lang.IllegalArgumentException")]
    ghosts, ensures, signals = to_clauses(rows["shop.Tax.tax(int)"] + rows["shop.Tax.rate(int)"])
    assert ghosts.splitlines()[0] == "boolean fromTest1 = cents == (1000);" and ensures[0]["expr"] == "!fromTest1 || ret == (100)"
    assert ensures[0]["from-test"].startswith("shop.TaxTest::testTax line 8")
    assert signals == [{"exception": "java.lang.IllegalArgumentException", "when": "percent == (-5)",
                        "from-test": "shop.TaxTest::testNegative line 19: Tax.rate(-5); fail(); catch IllegalArgumentException"}]


# --- with javac and the JUnit jar --------------------------------------------------------------

@pytest.fixture(scope="module")
def javac(tmp_path_factory):
    if shutil.which("javac") is None or not JUNIT.exists():
        pytest.skip("javac or the Defects4J JUnit jar not available")
    ws = workspace(tmp_path_factory.mktemp("quality") / "ws")
    classes, tests = ws / "classes", ws / "test-classes"
    classes.mkdir(); tests.mkdir()
    subprocess.run(["javac", "-g", "-d", str(classes)] + [str(p) for p in (ws / "src").rglob("*.java")], check=True)
    subprocess.run(["javac", "-g", "-cp", os.pathsep.join([str(classes), str(JUNIT)]), "-d", str(tests)]
                   + [str(p) for p in (ws / "test").rglob("*.java")], check=True)
    classpath = [str(classes), str(tests), str(JUNIT)]
    co = Checkout("Shop-1", ws, ws / "src", ws / "test", classes, tests, classpath, [TRIGGER], "java")
    compiled = Javac("javac", classpath, SourceIndex(co.roots), ws / "javac")
    compiled.checkout = co
    return compiled


def test_constructor_and_derived_clauses_run_with_the_tests(javac, tmp_path):
    ghosts, items, _ = to_clauses([{"guard": "cents == (1000)", "post": "ret == (100)", "test": "shop.TaxTest::testTax", "line": 6, "assertion": "a"}])
    specs = [{"method": "shop.Cart.<init>(shop.Pricing)", "requires": ["pricing != null"], "condition": "this.count() == 0"},
             {"method": "shop.Money.<init>(int)", "condition": "this.twice() == 2 * cents"},
             {"method": "shop.Tax.tax(int)", "pre-ghost": ghosts, "ensures": items}]
    dets = [check_spec(s, None, None, javac) for s in specs]
    ready = [{cid for cid, r in d["clauses"].items() if r["status"] == "pass"} for d in dets]
    assert all(ready), [d["clauses"] for d in dets]
    results, run = check_runtime(javac, specs, ready, tmp_path / "runtime")
    outcome = {key: r["outcome"] for key, r in results.items()}
    # Constructors are instrumented in their bodies; TaxTest runs as the test class named after Tax.
    assert outcome == {(0, "requires[1]"): "holds", (0, "condition"): "holds", (1, "condition"): "holds", (2, "ensures[1]"): "holds"}, results
    assert run["test_classes"][:2] == ["shop.CartTest", "shop.TaxTest"], run


def test_spectrum_ranks_methods_run_by_the_failing_test(javac, tmp_path):
    scores, run = spectrum(javac, ["shop.Cart.total()", "shop.Cart.add(shop.Cart.Item)", "shop.Cart.count()", "shop.Discount.price(shop.Cart.Item)"],
                           tmp_path / "spectrum")
    assert run["status"] == "ran", run
    assert scores["shop.Cart.total()"] == {"failing": 1, "passing": 0, "ochiai": 1.0, "classes": ["shop.CartTest"]}
    assert scores["shop.Cart.add(shop.Cart.Item)"]["passing"] >= 1 and scores["shop.Cart.add(shop.Cart.Item)"]["ochiai"] < 1.0
    assert scores["shop.Cart.count()"]["ochiai"] == 0.0


def test_natural_language_clauses_must_be_documented_prose():
    from specrepair.check import natural_problems
    context = {"evidence": [{"id": "doc:m", "kind": "doc", "text": "Returns the total of all items after discounts."}]}
    assert natural_problems("condition", {"expr": "the total of all items after discounts", "checkable": False}, ["doc:m"], context) == []
    for junk in ("true", "ret == items.size()", "(forall int i; a[i] == 0)", "/* any field is invalid */"):
        assert natural_problems("condition", {"expr": junk, "checkable": False}, ["doc:m"], context), junk
    assert natural_problems("signals", {"exception": "X", "when": "the moon is full", "checkable": False}, ["doc:m"], context)


def test_identity_with_a_new_object_is_rejected():
    from specrepair.check import identity_with_new
    assert identity_with_new("ret == new java.lang.Integer(3)") and identity_with_new("new X(1) != ret")
    assert not identity_with_new("ret.equals(new java.lang.Integer(3))") and not identity_with_new("ret == null")
    spec = {"method": "shop.Cart.total()", "condition": "ret == new java.lang.Integer(3)"}
    assert check_spec(spec, None, None, None, "x")["clauses"]["condition"]["checks"]["logic"]["status"] == "fail"


DOC_CONTEXT = {
    "methods": [{"method": "m.C.inv()", "declaration": "public C inv()", "file": "m/C.java", "selection": {"reasons": []},
                 "evidence": {"doc": "doc:m.C.inv()"}, "overrides": [{"method": "m.F.inv()", "evidence": "doc:m.F.inv()"}]}],
    "evidence": [{"id": "doc:m.C.inv()", "kind": "doc", "text": "/** {@inheritDoc} */"},
                 {"id": "doc:m.F.inv()", "kind": "doc", "text": "/**\n * Inverse.\n * @return the inverse\n * @throws ArithmeticException if this is zero\n */"},
                 {"id": "failure:T::t", "kind": "failure", "text": "expected INF"}],
    "tests": [{"trigger": "T::t", "failure": "failure:T::t"}],
}


def test_documented_behaviour_not_yet_covered_is_fed_back():
    from specrepair.assess import documented, feedback, uncovered
    assert documented(DOC_CONTEXT, "m.C.inv()") == [("return", "", "the inverse"), ("throws", "ArithmeticException", "if this is zero")]
    record = {"method": "m.C.inv()", "filtered": {"method": "m.C.inv()", "condition": "ret != null"}, "clauses": []}
    assert uncovered(DOC_CONTEXT, record) == ["@throws ArithmeticException if this is zero"]
    assert "- @throws ArithmeticException if this is zero" in feedback(record, uncovered(DOC_CONTEXT, record))


def test_the_consistency_check_drops_a_clause_but_never_a_test_assertion(monkeypatch):
    from specrepair import assess
    spec = {"method": "m.C.inv()", "condition": "ret != null",
            "ensures": [{"expr": "!fromTest1 || ret.isInfinite()", "from-test": "T::t line 3"}],
            "signals": [{"exception": "java.lang.ArithmeticException", "when": "this.isZero()"}]}
    rows = [{"id": c, "field": f, "clause": b, "decision": "kept", "filtered_id": c} for c, f, b in clauses(spec)]
    record = {"method": "m.C.inv()", "filtered": spec, "filtered_evidence": {c: ["doc:m.F.inv()"] for c, _, _ in clauses(spec)},
              "filtered_status": {}, "clauses": rows}
    answer = {"conflicts": [{"ids": ["ensures[1]", "signals[1]"], "drop": "ensures[1]", "explanation": "zero must throw",
                             "evidence": ["doc:m.F.inv()"]}]}
    replies = iter([json.dumps(answer), json.dumps({"confirmed": True, "situation": "this is zero"})])
    asked = []
    monkeypatch.setattr(assess, "ask", lambda messages, model: (asked.append(messages[0]["content"]) or next(replies), {}))
    result = assess.consistency(DOC_CONTEXT, record, "m")
    # The test assertion wins: the signals clause it conflicts with is dropped instead, once a second request confirms it.
    assert asked == [assess.CONSISTENCY, assess.CONFIRM]
    assert result["dropped"] == ["signals[1]"]
    assert [c for c, _, _ in clauses(record["filtered"])] == ["condition", "ensures[1]"]
    assert rows[2]["decision"] == "rejected" and rows[2]["reason"].startswith("consistency")


def _record(spec, status):
    rows = [{"id": c, "field": f, "clause": b, "decision": "kept", "filtered_id": c} for c, f, b in clauses(spec)]
    return {"method": spec["method"], "filtered": spec, "filtered_evidence": {c: ["doc:m.F.inv()"] for c, _, _ in clauses(spec)},
            "filtered_status": status, "clauses": rows}


def test_a_claimed_contradiction_is_dropped_only_when_confirmed_and_not_refuted_by_the_test_run(monkeypatch):
    from specrepair import assess
    spec = {"method": "m.C.inv()", "condition": "ret != null", "signals": [{"exception": "java.lang.ArithmeticException", "when": "this.isZero()"}]}
    claim = {"conflicts": [{"ids": ["condition", "signals[1]"], "drop": "condition", "explanation": "the test expects INF",
                            "evidence": ["failure:T::t"]}]}
    # The tests ran the clause and it held: a contradiction with the tests alone is refuted, no confirmation asked.
    monkeypatch.setattr(assess, "ask", lambda messages, model: (json.dumps(claim), {}))
    result = assess.consistency(DOC_CONTEXT, _record(spec, {"condition": {"runtime": "holds", "tests": 3}}), "m")
    assert result["dropped"] == [] and result["log"]["refused"][0]["id"] == "condition"
    # Not run: a second request must give a concrete situation; "not confirmed" keeps the clause.
    replies = iter([json.dumps(claim), json.dumps({"confirmed": False, "situation": "the guard excludes that input"})])
    monkeypatch.setattr(assess, "ask", lambda messages, model: (next(replies), {}))
    result = assess.consistency(DOC_CONTEXT, _record(spec, {"condition": {"runtime": "not_reached"}}), "m")
    assert result["dropped"] == [] and result["log"]["confirmations"][0]["confirmed"] is False


def test_the_normal_result_filter_is_decided_by_the_test_run():
    from specrepair.assess import only_tests_failed
    from specrepair.check import test_conflicts
    context = {"tests": [{"trigger": TRIGGER, "expects_exception": False, "source": "test:T.t()"}],
               "evidence": [{"id": "test:T.t()", "kind": "test", "text": "assertEquals(0, cart.total());"}]}
    signals = {"exception": "java.lang.IllegalArgumentException", "when": "this.items.size() > 5"}
    assert test_conflicts("signals", ["test:T.t()"], context, signals)
    # "never throws" agrees with a normal result.
    assert test_conflicts("signals", ["test:T.t()"], context, dict(signals, when="false")) == []
    spec = {"method": "shop.Cart.total()", "signals": [signals, dict(signals, when="this.items.isEmpty()")]}
    links = {"signals[1]": ["test:T.t()"], "signals[2]": ["test:T.t()"]}
    dets = [check_spec(spec, links, context, None, "no checkout")]
    assert all(only_tests_failed(dets[0]["clauses"][c]) for c in ("signals[1]", "signals[2]"))
    held_elsewhere = {"outcome": "holds", "holds": 4, "holds_failing": 0, "holds_passing": 4, "held_failing": [],
                      "violated_failing": [], "violated_passing": [], "tests": 2}
    held_on_failing = dict(held_elsewhere, holds_failing=1, held_failing=[TRIGGER])
    attach_runtime(dets, {(0, "signals[1]"): held_elsewhere, (0, "signals[2]"): held_on_failing}, [spec], context)
    # The failing test's input never met `when`: the clause asks nothing of it and stays.
    assert dets[0]["clauses"]["signals[1]"]["checks"]["tests"]["status"] == "pass"
    assert dets[0]["clauses"]["signals[1]"]["status"] != "fail"          # (type checks undecided without javac)
    # It met `when` there and the method threw: the clause makes the failure required.
    assert dets[0]["clauses"]["signals[2]"]["status"] == "fail"
    assert dets[0]["clauses"]["signals[2]"]["runtime"]["outcome"] == "contradicts_failing_test"


def test_the_run_records_which_failing_tests_a_clause_held_on():
    status = {TRIGGER: "fail", "shop.CartTest::other": "pass"}
    counts = [(TRIGGER, 0, 2, 0, 0), ("shop.CartTest::other", 0, 1, 0, 0)]
    result, _ = outcomes([(0, "signals[1]")], status, counts, [TRIGGER])
    assert result[(0, "signals[1]")]["held_failing"] == [TRIGGER] and result[(0, "signals[1]")]["outcome"] == "holds"


def test_a_clause_no_test_ran_is_kept_only_on_documentation_or_a_test():
    det = {"status": "pass", "checks": {}, "runtime": {"outcome": "not_reached"}}
    supported = {"verdict": "supported"}
    assert decide(det, supported, False, "", ["doc:m.C.f()"])[0] == "kept"
    assert decide(det, supported, False, "", ["test:T.t()", "comments:m.C.f()"])[0] == "kept"
    assert decide(det, supported, False, "", ["code:m.C.f()", "comments:m.C.f()"]) == (
        "unresolved", "not checked by any test and not stated by the documentation or a test (not_reached)")
    # Run by the tests: the test run supports it.
    assert decide(dict(det, runtime={"outcome": "holds", "tests": 2}), supported, False, "", ["test:T.t()"])[0] == "kept"


def test_a_signals_clause_only_the_failing_test_reaches_exposes_the_failure():
    never = {"outcome": "never_held", "violated_failing": [TRIGGER], "violated_passing": [], "holds": 0, "tests": 1}
    spec = {"method": "shop.Cart.total()", "signals": [{"exception": "java.lang.ArithmeticException", "when": "this.items.size() > 5"}],
            "condition": "ret == -1"}
    dets = [check_spec(spec, None, None, None, "no checkout")]
    context = {"tests": [{"trigger": TRIGGER, "expects_exception": True}]}
    attach_runtime(dets, {(0, "signals[1]"): dict(never), (0, "condition"): dict(never)}, [spec], context)
    assert dets[0]["clauses"]["signals[1]"]["runtime"]["outcome"] == "exposes"
    assert dets[0]["clauses"]["condition"]["runtime"]["outcome"] == "never_held"


# --- exceptions in the test run, generation without the body, clause shape ------------------------

def test_a_thrown_exception_is_checked_against_never_throws_and_test_derived_clauses(javac, tmp_path):
    spec = {"method": "shop.Tax.rate(int)", "pre-ghost": "boolean fromTest1 = percent == (-5);",
            "condition": "ret >= 0",
            "ensures": [{"expr": "!fromTest1 || ret == 0", "from-test": "shop.TaxTest::testNegative line 19"}],
            "signals": [{"exception": "java.lang.IllegalArgumentException", "when": "false"}]}
    dets = [check_spec(spec, None, None, javac)]
    ready = [{cid for cid, r in dets[0]["clauses"].items() if r["status"] == "pass"}]
    assert ready == [{"condition", "ensures[1]", "signals[1]"}], dets[0]["clauses"]
    results, _ = check_runtime(javac, [spec], ready, tmp_path / "runtime")
    # testNegative passes because rate(-5) throws: "never throws" and the guarded test clause are violated there;
    # the plain condition is only aborted (not counted).
    assert results[(0, "signals[1]")]["outcome"] == "violated_passing", results
    assert results[(0, "ensures[1]")]["outcome"] == "violated_passing", results
    assert results[(0, "condition")]["outcome"] in ("holds", "not_reached"), results


def test_an_exit_clause_aborted_by_the_failing_test_is_reported():
    from specrepair.assess import aborted_by
    context = {"tests": [{"trigger": TRIGGER, "expects_exception": False, "failure": "failure:t"}],
               "evidence": [{"id": "failure:t", "kind": "failure", "text": "java.lang.NullPointerException\n\tat shop.Cart.total(Cart.java:9)"}]}
    runtime = {"outcome": "not_reached", "aborted_failing": [TRIGGER]}
    assert aborted_by(runtime, "shop.Cart.total()", context) == [TRIGGER]
    assert aborted_by(runtime, "shop.Cart.add(shop.Cart.Item)", context) == []
    status, counts = {TRIGGER: "fail"}, [(TRIGGER, 0, 0, 0, 0, 1)]
    assert outcomes([(0, "condition")], status, counts, [TRIGGER])[0][(0, "condition")]["aborted_failing"] == [TRIGGER]
    from specrepair.backend import status_line
    assert "the method threw before this could be checked" in status_line("condition", {"runtime": "not_run", "aborted_by": [TRIGGER]})


def test_never_throws_is_not_a_contradiction():
    spec = {"method": "shop.Cart.total()", "signals": [{"exception": "java.lang.IllegalStateException", "when": "false"}]}
    assert check_spec(spec, None, None, None, "x")["clauses"]["signals[1]"]["checks"]["logic"]["status"] == "pass"


def test_fixed_inputs_joined_to_a_result_must_be_an_implication():
    from specrepair.check import conjoined_inputs, parameters
    context = {"methods": [{"method": "m.S.chi(double[], long[])", "declaration": "public double chi(double[] expected, java.util.Map<String, Long> observed, int n)"}]}
    params = parameters("m.S.chi(double[], long[])", context)
    assert params == {"expected", "observed", "n"}
    assert conjoined_inputs("condition", "n == 3 && ret == 1.5", params)
    assert conjoined_inputs("condition", "n.equals(\"a b\") && ret > 0", params)
    assert conjoined_inputs("condition", "!(n == 3) || ret == 1.5", params) == []
    assert conjoined_inputs("condition", "this.size == 0 && ret == null", params) == []
    assert conjoined_inputs("requires", "n == 3 && expected != null", params) == []


def test_entry_exit_clauses_are_written_without_the_body_and_internal_ones_need_evidence(monkeypatch):
    from specrepair import generate
    context = {"bug_id": "X-1", "tests": [],
               "methods": [{"method": "m.C.f(int)", "declaration": "public int f(int x)", "file": "m/C.java",
                            "selection": {"reasons": []}, "evidence": {"doc": "doc:f", "code": "code:f"}}],
               "evidence": [{"id": "doc:f", "kind": "doc", "text": "/** @return x plus one */"},
                            {"id": "code:f", "kind": "code", "text": "public int f(int x) { int y = x + 2; return y; }"}]}
    internal = {"location": {"file": "m/C.java", "method": "m.C.f(int)", "anchor": "return y;", "position": "before"},
                "when": "true", "condition": "y == x + 1"}
    replies = iter([
        json.dumps({"method": "m.C.f(int)", "condition": {"expr": "ret == x + 1", "evidence": ["doc:f"]},
                    "internal-conditions": [dict(internal, evidence=["doc:f"])]}),
        json.dumps({"internal-conditions": [dict(internal, evidence=["code:f"])]}),
        json.dumps({"internal-conditions": [dict(internal, evidence=["doc:f"])]}),
    ])
    seen = []
    monkeypatch.setattr(generate, "ask", lambda messages, model: (seen.append(messages[-1]["content"]) or next(replies), {}))
    result = generate.generate_method(context, context["methods"][0], "m")
    # First request: no implementation, and its internal conditions are dropped; second: the body, and code-only evidence refused.
    assert "x + 2" not in seen[0] and "x + 2" in seen[1] and "code alone does not support it" in seen[2]
    assert result["spec"]["condition"] == "ret == x + 1"
    assert result["spec"]["internal-conditions"] == [internal] and result["evidence"]["internal[1]"] == ["doc:f"]
