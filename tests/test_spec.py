"""Specification format: the hand-written examples and the format checks."""
from pathlib import Path

import pytest
import yaml

from specrepair.spec import checkable, clauses, evidence_problems, load, problems

EXAMPLES = Path(__file__).resolve().parents[1] / "data/spec-examples"
LOCATION = {"file": "A.java", "method": "A.f()", "anchor": "q.next().get()", "position": "after"}


@pytest.mark.parametrize("bug", sorted(p.name.split(".")[0] for p in EXAMPLES.glob("*.spec.yaml")))
def test_examples_are_well_formed_and_linked(bug):
    links = yaml.safe_load((EXAMPLES / (bug + ".evidence.yaml")).read_text())
    for spec in load((EXAMPLES / (bug + ".spec.yaml")).read_text()):
        assert problems(spec) == []
        assert evidence_problems(spec, links[spec["method"]]) == []


def test_clause_ids_and_checkable():
    spec = load((EXAMPLES / "Gson-5.spec.yaml").read_text())[0]
    assert [(c, checkable(x)) for c, _, x in clauses(spec)] == [("condition", True), ("signals[1]", False)]
    links = {"condition": ["doc:X"], "signals[1]": ["code:X"]}
    assert any("needs documentation or test evidence" in p for p in evidence_problems(spec, links))
    assert evidence_problems(spec, dict(links, **{"signals[1]": ["assertion:T.t():12"]})) == []


def test_insufficient_evidence_excludes_clauses():
    assert problems({"method": "A.f()", "insufficient_evidence": "no documented behaviour"}) == []
    assert any("excludes other fields" in p for p in problems({"method": "A.f()", "insufficient_evidence": "x", "condition": "ret > 0"}))
    assert any("give the reason" in p for p in problems({"method": "A.f()", "insufficient_evidence": " "}))
    assert any("no clause" in p for p in problems({"method": "A.f()", "pre-ghost": "int a = 1;"}))


def test_binds_must_name_a_part_of_the_anchor_after_it_runs():
    ok = {"location": LOCATION, "binds": {"value": "q.next()"}, "when": "value != null", "condition": "q.isEmpty()"}
    assert problems({"method": "A.f()", "internal-conditions": [ok]}) == []
    bad = dict(ok, binds={"value": "q.peek()", "ret": "q.next()"}, location=dict(LOCATION, position="before"))
    found = problems({"method": "A.f()", "internal-conditions": [bad]})
    assert any("must occur in the anchor" in p for p in found) and any("invalid name 'ret'" in p for p in found)
    assert any("position after" in p for p in found)


def test_signals_with_requires_excluding_the_same_input_is_rejected():
    spec = {"method": "A.f(Object, Object)", "requires": ["a != null"],
            "signals": [{"exception": "java.lang.IllegalArgumentException", "when": "(a == null) && b == null"}]}
    assert any("requires[1] excludes inputs that signals[1]" in p for p in problems(spec))
    spec["requires"] = ["b != null || a != null"]
    assert problems(spec) == []          # not syntactically the negation of a conjunct: Step 4 decides


def test_unknown_fields_and_bad_locations():
    found = problems({"method": "A.f()", "postcondition": "x", "internal-conditions": [{"location": {"file": "A.java", "position": "inside", "line": 0}, "condition": "x"}]})
    assert any("unknown field 'postcondition'" in p for p in found)
    assert any("location.anchor: required" in p for p in found) and any("before or after" in p for p in found) and any("positive integer" in p for p in found)


def test_condition_may_be_unchecked_text_but_checked_clauses_must_be_java():
    from specrepair.spec import java_problems
    spec = {"method": "A.f()", "condition": {"expr": "ret is the parsed date", "checkable": False}}
    assert problems(spec) == [] and java_problems(spec) == []
    spec = {"method": "A.f()", "condition": "ret is the parsed date", "signals": [{"exception": "java.text.ParseException", "when": "s.isEmpty()"}]}
    assert problems(spec) == [] and len(java_problems(spec)) == 1 and "condition" in java_problems(spec)[0]
