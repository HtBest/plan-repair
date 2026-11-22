"""Steps 1-2 on a controlled program (JUnit 3, interface dispatch, no Defects4J)."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from specrepair.context import collect
from specrepair.defects4j import Checkout
from specrepair.methods import Limits, failure_location, neighbourhood, select
from specrepair.source import SourceIndex

FIXTURE = Path(__file__).parent / "fixtures/shop"
JUNIT = Path(__file__).resolve().parents[2] / "tmp/defects4j/framework/projects/lib/junit-4.12-hamcrest-1.3.jar"
TRACE = """--- shop.CartTest::testThresholdIsInclusive
junit.framework.AssertionFailedError: expected:<900> but was:<1000>
\tat junit.framework.Assert.fail(Assert.java:57)
\tat junit.framework.Assert.failNotEquals(Assert.java:329)
\tat junit.framework.Assert.assertEquals(Assert.java:78)
\tat junit.framework.TestCase.assertEquals(TestCase.java:244)
\tat shop.CartTest.testThresholdIsInclusive(CartTest.java:12)
\tat java.base/jdk.internal.reflect.NativeMethodAccessorImpl.invoke0(Native Method)
"""
NPE = """--- shop.CartTest::testX
java.lang.NullPointerException
\tat shop.Discount.price(Discount.java:6)
\tat shop.Cart.total(Cart.java:25)
\tat shop.CartTest.testThresholdIsInclusive(CartTest.java:12)
Caused by: java.lang.IllegalStateException: inner
\tat shop.Cart$Item.cents(Cart.java:37)
"""


@pytest.fixture(scope="module")
def checkout(tmp_path_factory):
    root = tmp_path_factory.mktemp("shop")
    shutil.copytree(FIXTURE, root / "ws")
    workspace = root / "ws"
    classes, tests = workspace / "classes", workspace / "test-classes"
    classes.mkdir(); tests.mkdir()
    subprocess.run(["javac", "-g", "-d", str(classes)] + [str(p) for p in (workspace / "src").rglob("*.java")], check=True)
    subprocess.run(["javac", "-g", "-cp", os.pathsep.join([str(classes), str(JUNIT)]), "-d", str(tests)] + [str(p) for p in (workspace / "test").rglob("*.java")], check=True)
    co = Checkout("Shop-1", workspace, workspace / "src", workspace / "test", classes, tests, [str(classes), str(tests), str(JUNIT)],
                  ["shop.CartTest::testThresholdIsInclusive"], "java")
    co.failures[co.triggers[0]] = TRACE
    return co


def test_index_signatures_constructors_inner_classes_and_types(checkout):
    index = SourceIndex(checkout.roots)
    assert index.methods["shop.Cart.total()"].bytecode_signature == "shop.Cart.total()I"
    assert index.methods["shop.Cart.<init>(shop.Pricing)"].bytecode_signature == "shop.Cart.<init>(Lshop/Pricing;)V"
    assert index.methods["shop.Cart.Item.<init>(java.lang.String, int)"].bytecode_signature == "shop.Cart$Item.<init>(Ljava/lang/String;I)V"
    assert index.methods["shop.Discount.price(shop.Cart.Item)"].bytecode_signature == "shop.Discount.price(Lshop/Cart$Item;)I"
    assert index.types["shop.Discount"].interfaces == ["shop.Pricing"]
    assert [f["name"] for f in index.types["shop.Cart"].fields] == ["items", "pricing"]
    assert index.at("Cart.java", 37, "shop.Cart$Item").name == "cents"
    # Bounded type variables erase to their bound.
    assert index.methods["shop.Ranking.first(java.util.List)"].bytecode_signature == "shop.Ranking.first(Ljava/util/List;)Ljava/lang/Number;"
    assert index.methods["shop.Ranking.best(java.lang.Comparable, java.lang.Comparable)"].bytecode_signature == "shop.Ranking.best(Ljava/lang/Comparable;Ljava/lang/Comparable;)Ljava/lang/Comparable;"


def test_failure_location_assertion_and_deepest_cause(checkout):
    index = SourceIndex(checkout.roots)
    location = failure_location(TRACE, index, [str(checkout.test_root)])
    assert location["kind"] == "assertion" and location["method"] == "shop.CartTest.testThresholdIsInclusive()" and location["line"] == 12
    location = failure_location(NPE, index, [str(checkout.test_root)])
    # Deepest cause first; production code before tests.
    assert location["kind"] == "exception" and location["method"] == "shop.Cart.Item.cents()" and location["exception"] == "java.lang.NullPointerException"
    assert [f["method"] for f in location["frames"]][:3] == ["shop.Cart.Item.cents()", "shop.Discount.price(shop.Cart.Item)", "shop.Cart.total()"]


@pytest.mark.integration
def test_selection_ranks_executed_by_distance_and_reserves_unexecuted(checkout, tmp_path):
    index = SourceIndex(checkout.roots)
    location = failure_location(TRACE, index, [str(checkout.test_root)])
    location["trigger"] = checkout.triggers[0]
    executed = {m.bytecode_signature for m in index.methods.values() if m.name in ("total", "price", "cents", "add", "<init>", "testThresholdIsInclusive", "setUp")}
    graph = neighbourhood(checkout, index, checkout.triggers[0], location, sorted(executed), tmp_path, Limits())
    reached = {r["method"]: r for r in graph["methods"]}
    assert "shop.Discount.price(Lshop/Cart$Item;)I" in reached and "shop.Cart.total()I" in reached
    # The threshold condition controls the returned price: a real dependency path.
    assert reached["shop.Discount.price(Lshop/Cart$Item;)I"]["distance"] <= reached["shop.Cart$Item.cents()I"]["distance"] + 1
    selected = select(index, [str(checkout.test_root)], [location], [graph], executed, Limits(max_methods=4, unexecuted_share=0.25, max_near=0))
    names = [s.method for s in selected]
    assert len(selected) <= 4 and "shop.Discount.price(shop.Cart.Item)" in names and "shop.Cart.total()" in names
    assert all(s.executed for s in selected[:-1]) or any(not s.executed for s in selected)
    assert not any("CartTest" in n for n in names)          # tests are context, not targets
    assert all(s.reasons for s in selected)
    unexecuted = [s for s in selected if not s.executed]
    assert all("not executed" in " ".join(s.reasons) for s in unexecuted)
    # The budget grows with the bug: without a spectrum, every executed method within distance 1 is selected.
    near = [n for n, d, ran, _ in select.ranked if ran and d <= 1]
    small = Limits(max_methods=1, unexecuted_share=0.0)
    grown = [s.method for s in select(index, [str(checkout.test_root)], [location], [graph], executed, small)]
    assert grown == near and near
    # With a spectrum, distance 2 counts too, best score first, and generic methods (low score) are left out.
    pool = [(n, d) for n, d, ran, _ in select.ranked if ran and d <= 2]
    far = [n for n, d in pool if d > 0][-1]
    scores = {n: {"ochiai": 0.05 if n == far else 0.5, "failing": 1, "passing": 3} for n, _ in pool}
    ranked = [s.method for s in select(index, [str(checkout.test_root)], [location], [graph], executed, small, None, scores)]
    assert far not in ranked and set(ranked) == {n for n, _ in pool} - {far}


@pytest.mark.integration
def test_context_file_has_evidence_ids_locations_and_structure(checkout, tmp_path):
    index = SourceIndex(checkout.roots)
    location = failure_location(TRACE, index, [str(checkout.test_root)])
    location["trigger"] = checkout.triggers[0]
    executed = {m.bytecode_signature for m in index.methods.values()}
    graph = neighbourhood(checkout, index, checkout.triggers[0], location, sorted(executed), tmp_path / "a", Limits())
    selected = select(index, [str(checkout.test_root)], [location], [graph], executed, Limits())
    methods = {"status": "PASS", "limits": {}, "selected": [s.__dict__ for s in selected], "relationships": [],
               "tests": [{"trigger": checkout.triggers[0], "status": "PASS", "location": location}]}
    context = collect(checkout, methods, tmp_path / "b")
    evidence = {e["id"]: e for e in context["evidence"]}
    price = next(m for m in context["methods"] if m["method"] == "shop.Discount.price(shop.Cart.Item)")
    assert evidence[price["evidence"]["code"]]["start_line"] == 5 and evidence[price["evidence"]["code"]]["file"] == "shop/Discount.java"
    assert "not a description of correct behaviour" in evidence[price["evidence"]["code"]]["note"]
    assert "threshold should be inclusive" in evidence[price["evidence"]["comments"]]["text"]
    assert price["declaring_type"]["supertypes"][0]["type"] == "shop.Pricing"
    assert any(o["method"] == "shop.Pricing.price(shop.Cart.Item)" for o in price["overrides"])
    assert "never negative" in evidence[price["overrides"][0]["evidence"]]["text"]
    test = context["tests"][0]
    assert evidence[test["source"]]["kind"] == "test" and any("assertEquals(900" in evidence[a]["text"] for a in test["assertions"])
    assert test["failure_location"]["note"].startswith("Where the failure is observed")
    assert test["expectation"] == {"assertion": "assertEquals(900, cart.total())", "line": 12, "required": "900", "computed": "cart.total()",
                                   "swapped": False, "required_value": "900", "computed_value": "1000"}
    assert test["expects_exception"] is False
    assert "Contract inherited from shop.Pricing" in evidence[price["overrides"][0]["evidence"]]["note"]
    assert json.loads((tmp_path / "b/context.json").read_text())["schema_version"] == "1.0"


SWAPPED = """package m;
import org.junit.Test;
public class ComplexTest {
    @Test public void zero() { assertEquals(Complex.ZERO.reciprocal(), Complex.INF); }
    @Test public void tolerance() { assertEquals("msg", 1.5, half(3), 1e-9); }
    @Test(expected = ArithmeticException.class) public void throwsOnZero() { divide(1, 0); }
    public void caught() { try { divide(1, 0); fail("no exception"); } catch (ArithmeticException e) { } }
    public void checked() {
        try { divide(1, 0); fail("no exception"); }
        catch (ArithmeticException e) {
            assertTrue(e.getMessage().contains("zero"));
        }
    }
}
"""


def test_assertion_reading_and_swapped_arguments(tmp_path):
    from specrepair.context import expectation, expects_exception
    (tmp_path / "m").mkdir()
    (tmp_path / "m/ComplexTest.java").write_text(SWAPPED)
    index = SourceIndex([str(tmp_path)])
    test = lambda name: index.methods["m.ComplexTest." + name + "()"]
    # The computed value is passed first: the message's labels are swapped, and the requirement is Complex.INF.
    read = expectation(test("zero"), 4, "expected:<(NaN, NaN)> but was:<(Infinity, Infinity)>")
    assert (read["required"], read["computed"], read["swapped"]) == ("Complex.INF", "Complex.ZERO.reciprocal()", True)
    assert (read["required_value"], read["computed_value"]) == ("(Infinity, Infinity)", "(NaN, NaN)")
    read = expectation(test("tolerance"), 5, "")
    assert (read["required"], read["computed"], read["swapped"]) == ("1.5", "half(3)", False) and "required_value" not in read
    assert expectation(test("zero"), 5, "") is None
    assert [expects_exception(test(n)) for n in ("zero", "throwsOnZero", "caught")] == [False, True, True]
    # With the failing line: only a try { ... fail() } catch around it counts.
    assert expects_exception(test("caught"), 7) is True and expects_exception(test("caught"), 4) is False
    # A failed check on the caught exception (e.g. its message): the test still expects the exception.
    assert expects_exception(test("checked"), 11) is True


@pytest.mark.integration
def test_executed_line_filter_prunes_unrun_statements(checkout, tmp_path):
    from specrepair.defects4j import covered_lines, covered_methods
    index = SourceIndex(checkout.roots)
    location = failure_location(TRACE, index, [str(checkout.test_root)])
    location["trigger"] = checkout.triggers[0]
    # What the failing test executed: Discount.price never takes the discount branch (line 9).
    lines = {"shop.Discount": [5, 6, 8, 11], "shop.Cart": [7, 8, 10, 14, 15, 23, 24, 25, 27], "shop.Cart$Item": [36, 37],
             "shop.CartTest": [8, 11, 12]}
    executed = sorted(m.bytecode_signature for m in index.methods.values() if m.name not in ("count", "label", "testNullItem"))
    full = neighbourhood(checkout, index, checkout.triggers[0], location, executed, tmp_path / "full", Limits(executed_lines_only=False))
    filtered = neighbourhood(checkout, index, checkout.triggers[0], location, executed, tmp_path / "filtered", Limits(), lines)
    assert filtered["line_filter"] and filtered["pruned_statements"] > 0 and not full["line_filter"]
    assert filtered["statements_reached"] < full["statements_reached"]
    selected = [s.method for s in select(index, [str(checkout.test_root)], [location], [filtered], set(executed), Limits(max_methods=4))]
    assert "shop.Discount.price(shop.Cart.Item)" in selected


def test_class_outline_is_bounded(tmp_path):
    from specrepair.context import Evidence, type_context, MAX_FIELD_TEXT
    package = tmp_path / "big"; package.mkdir()
    fields = "\n".join("  static final String F%d = \"%s\";" % (i, "x" * 500) for i in range(200))
    (package / "Big.java").write_text("package big;\npublic class Big {\n  private int size;\n" + fields + "\n}\n")
    index = SourceIndex([str(tmp_path)])
    ev = Evidence()
    info = type_context(index.types["big.Big"], ev, index)
    text = ev.items[info["evidence"]]["text"]
    assert len(text) < 60 * (MAX_FIELD_TEXT + 10) + 500 and "private int size" in text.splitlines()[1] and "more field declarations omitted" in text
    assert len(info["fields"]) == 201
