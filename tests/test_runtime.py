"""Step 4 runtime check on the shop fixture: clauses compiled into the buggy program, tests run once."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from specrepair.assess import attach_runtime, decide
from specrepair.check import Javac, check_spec
from specrepair.defects4j import Checkout
from specrepair.runtime import JUNIT, apply, check_runtime
from specrepair.source import SourceIndex

FIXTURE = Path(__file__).parent / "fixtures/shop"
# A passing test of Discount: prices below the threshold are unchanged.
DISCOUNT_TEST = """package shop;

import junit.framework.TestCase;

public class DiscountTest extends TestCase {
    public void testCheapItemsAreNotDiscounted() { assertEquals(500, new Discount().price(new Cart.Item("pen", 500))); }
}
"""
PRICE = "shop.Discount.price(shop.Cart.Item)"
at = lambda anchor: {"file": "shop/Discount.java", "method": PRICE, "anchor": anchor, "position": "before"}
SPECS = [
    {"method": PRICE,
     "condition": "!(item.cents() == 1000) || ret == 900",                  # the failing test's expectation: exposes
     "internal-conditions": [{"location": at("return cents;"), "when": "true", "condition": "cents < 1000"},   # exposes
                             {"location": at("return cents;"), "when": "true", "condition": "cents > 1000"}]},  # violated on DiscountTest
    {"method": "shop.Cart.add(shop.Cart.Item)",
     "signals": [{"exception": "java.lang.IllegalArgumentException", "when": "item == null"},     # holds (testNullItem)
                 {"exception": "java.lang.NullPointerException", "when": "item == null"}]},       # violated on a passing test
    {"method": "shop.Cart.total()", "pre-ghost": "int n = items.size();", "condition": "ret >= 0 || n == 0",   # holds
     "requires": ["this.items.size() > 5"]},                                                       # violated on the failing test, never held: never_held
    {"method": "shop.Cart.count()", "condition": "ret >= 0"},                                      # never called: not reached
]


@pytest.fixture(scope="module")
def javac(tmp_path_factory):
    if shutil.which("javac") is None or not JUNIT.exists():
        pytest.skip("javac or the Defects4J JUnit jar not available")
    workspace = tmp_path_factory.mktemp("shop") / "ws"
    shutil.copytree(FIXTURE, workspace)
    (workspace / "test/shop/DiscountTest.java").write_text(DISCOUNT_TEST)
    classes, tests = workspace / "classes", workspace / "test-classes"
    classes.mkdir()
    tests.mkdir()
    subprocess.run(["javac", "-g", "-d", str(classes)] + [str(p) for p in (workspace / "src").rglob("*.java")], check=True)
    subprocess.run(["javac", "-g", "-cp", os.pathsep.join([str(classes), str(JUNIT)]), "-d", str(tests)]
                   + [str(p) for p in (workspace / "test").rglob("*.java")], check=True)
    classpath = [str(classes), str(tests), str(JUNIT)]
    co = Checkout("Shop-1", workspace, workspace / "src", workspace / "test", classes, tests, classpath,
                  ["shop.CartTest::testThresholdIsInclusive"], "java")
    compiled = Javac("javac", classpath, SourceIndex(co.roots), workspace / "javac")
    compiled.checkout = co
    return compiled


def test_clauses_run_with_the_tests(javac, tmp_path):
    dets = [check_spec(spec, None, None, javac) for spec in SPECS]
    ready = [{cid for cid, r in d["clauses"].items() if r["status"] == "pass"} for d in dets]
    assert all(ready), [d["clauses"] for d in dets]
    results, run = check_runtime(javac, SPECS, ready, tmp_path / "runtime")
    assert run["status"] == "ran" and run["triggers_failed"] == ["shop.CartTest::testThresholdIsInclusive"], run
    assert run["test_classes"][:2] == ["shop.CartTest", "shop.DiscountTest"]
    outcome = {(i, cid): r["outcome"] for (i, cid), r in results.items()}
    assert outcome == {(0, "condition"): "exposes", (0, "internal[1]"): "exposes", (0, "internal[2]"): "violated_passing",
                       (1, "signals[1]"): "holds", (1, "signals[2]"): "violated_passing",
                       (2, "condition"): "holds", (2, "requires[1]"): "never_held", (3, "condition"): "not_reached"}
    assert results[(1, "signals[2]")]["violated_passing"] == ["shop.CartTest::testNullItem"]
    # Decisions: exposing clauses are kept whatever the assessor says; violated ones fail the runtime check.
    attach_runtime(dets, results)
    contradicted = {"verdict": "contradicted"}
    assert decide(dets[0]["clauses"]["condition"], contradicted, False) == ("kept", "exposes the failure (runtime) against the assessor's verdict contradicted")
    assert decide(dets[1]["clauses"]["signals[2]"], {"verdict": "supported"}, False)[0] == "rejected"
    assert "violated on the passing test shop.CartTest::testNullItem" in dets[1]["clauses"]["signals[2]"]["checks"]["runtime"]["problems"][0]


def test_an_instrumentation_that_does_not_compile_is_reported_not_run(javac, tmp_path):
    spec = {"method": "shop.Cart.count()", "condition": "ret >= 0"}
    # A clause that passed the compile check but whose wrapper cannot compile (here: forced by an unknown method).
    results, run = check_runtime(javac, [spec, {"method": "shop.Cart.noSuchMethod()", "condition": "true"}], [{"condition"}, {"condition"}],
                                 tmp_path / "runtime")
    assert results[(1, "condition")] == {"outcome": "not_run", "reason": "method not found in the checkout"}
    assert results[(0, "condition")]["outcome"] == "not_reached"


def test_edits_apply_in_offset_and_priority_order():
    assert apply("abcdef", [(3, 3, 0, "X"), (1, 2, 0, "B"), (3, 3, -1, "W")]) == "aBcWXdef"
