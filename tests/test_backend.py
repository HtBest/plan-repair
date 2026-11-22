"""Step 5: the common backend input and the loader the backends use."""
import json

import pytest

from specrepair import backend_inputs
from specrepair.backend import build, prepare

CONTEXT = {
    "bug_id": "Shop-1",
    "methods": [{"method": "shop.Cart.total()", "file": "shop/Cart.java", "start_line": 22, "end_line": 28, "declaration": "public int total()",
                 "selection": {"rank": 1, "executed": True, "distance": 0, "reasons": ["failure location"]}},
                {"method": "shop.Discount.price(shop.Cart.Item)", "file": "shop/Discount.java", "start_line": 5, "end_line": 12,
                 "declaration": "public int price(Cart.Item item)", "selection": {"rank": 2, "executed": True, "distance": 1, "reasons": ["callee"]}}],
    "relationships": [{"from": "shop.Cart.total()", "to": "shop.Discount.price(shop.Cart.Item)", "kind": "calls"},
                      {"from": "shop.Cart.total()", "to": "shop.Other.x()", "kind": "calls"}],
    "tests": [{"trigger": "shop.CartTest::testThresholdIsInclusive",
               "failure_location": {"method": "shop.CartTest.testThresholdIsInclusive", "line": 12, "message": "expected:<900>", "note": "x"}}],
}
SPEC = {"method": "shop.Discount.price(shop.Cart.Item)", "condition": "ret >= 0"}
EMPTY = {"method": "shop.Cart.total()", "insufficient_evidence": "nothing documented"}


def test_spec_configuration_renders_specs_and_dependencies():
    data = build(CONTEXT, [SPEC, EMPTY], "filtered_specs")
    assert not data["fallback"] and data["stats"]["methods_with_spec"] == 1 and data["stats"]["clauses"] == 1
    text = data["prompt_section"]
    assert "### shop.Discount.price(shop.Cart.Item)" in text and "ret >= 0" in text and "not proven correct" in text
    assert "shop.Cart.total() -> shop.Discount.price(shop.Cart.Item) (calls)" in text and "shop.Other.x()" not in text
    assert "it is not a fault localization" in text and "nothing documented" not in text
    assert [m["spec"] for m in data["methods"]] == [None, SPEC]


def test_dependency_context_gives_locations_and_code_only_when_enabled(monkeypatch):
    from specrepair import backend
    context = dict(CONTEXT, methods=[dict(CONTEXT["methods"][0], evidence={"code": "code:total"})],
                   evidence=[{"id": "code:total", "kind": "code", "text": "public int total() { return 0; }"}])
    text = build(context, [], "informal_plan_deps")["prompt_section"]
    assert "shop.Cart.total()" in text and "Code of the related methods" not in text and "return 0;" not in text
    monkeypatch.setattr(backend, "MAX_CODE", 12000)
    text = build(context, [], "informal_plan_deps")["prompt_section"]
    assert "Code of the related methods" in text and "public int total() { return 0; }" in text


def test_fallbacks_and_dependency_only_configuration():
    assert build(CONTEXT, [EMPTY], "generated_specs")["fallback_reason"] == "no method has a specification clause"
    data = build(CONTEXT, [SPEC], "filtered_specs", "no clause survived Step 4 filtering")
    assert data["fallback"] and data["prompt_section"] == ""
    deps = build(CONTEXT, [], "informal_plan_deps")
    assert not deps["fallback"] and deps["prompt_section"].startswith("## Dependency Context")


def test_backends_load_the_same_input(tmp_path, monkeypatch):
    for bug, step in (("Shop-1", "steps12"),):
        (tmp_path / step / bug).mkdir(parents=True)
        (tmp_path / step / bug / "context.json").write_text(json.dumps(CONTEXT))
    (tmp_path / "step4" / "Shop-1").mkdir(parents=True)
    (tmp_path / "step4" / "Shop-1" / "filtered-specs.yaml").write_text("method: shop.Discount.price(shop.Cart.Item)\ncondition: ret >= 0\n")
    summary = prepare("Shop-1", tmp_path / "steps12", tmp_path / "step3", tmp_path / "step4", tmp_path / "inputs")
    assert summary["generated_specs"]["fallback"] and not summary["filtered_specs"]["fallback"]
    monkeypatch.setenv(backend_inputs.ENV, str(tmp_path / "inputs"))
    data = backend_inputs.load("Shop", "1", "filtered_specs")
    result = backend_inputs.spec_result(data, "Shop", "1", 3)
    assert result["success"] and result["spec_final_verdict"] == "FILTERED" and "ret >= 0" in result["prompt_section"]
    fallback = backend_inputs.spec_result(backend_inputs.load("Shop", "1", "generated_specs"), "Shop", "1")
    assert fallback["prompt_section"] == "" and fallback["specrepair"]["fallback"] and fallback["spec_final_verdict"] == "FALLBACK"
    skipped = backend_inputs.no_spec_result(backend_inputs.load("Shop", "1", "generated_specs"), "Shop", "1")
    assert not skipped["success"] and skipped["failure_reason"] == backend_inputs.NO_SPEC
    plan = backend_inputs.with_dependencies("## Plan", backend_inputs.load("Shop", "1", "informal_plan_deps"))
    assert plan.startswith("## Plan\n\n## Dependency Context")
    with pytest.raises(FileNotFoundError):
        backend_inputs.load("Shop", "2", "filtered_specs")
