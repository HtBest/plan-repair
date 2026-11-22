"""Plain-language clauses for failing-test assertions that no Java clause was derived from (prose.py)."""
import json

from specrepair import prose
from specrepair.assess import decide
from specrepair.backend import status_line
from specrepair.check import natural_problems
from specrepair.generate import add_prose
from specrepair.spec import clauses, evidence_problems, problems

CONTEXT = {
    "bug_id": "X-1",
    "methods": [{"method": "m.Parser.parse(java.lang.String)", "declaration": "public Node parse(String text)", "file": "m/Parser.java",
                 "selection": {"reasons": [], "executed": True}, "evidence": {}}],
    "evidence": [
        {"id": "test:m.ParserTest.testNested()", "kind": "test", "text": "void testNested() { Node n = build(\"a(b)\"); assertEquals(\"b\", n.child(0).name()); }"},
        {"id": "assertion:m.ParserTest.testNested():3", "kind": "assertion", "text": "assertEquals(\"b\", n.child(0).name())"},
        {"id": "assertion:m.ParserTest.testNested():4", "kind": "assertion", "text": "assertEquals(1, n.size())"},
    ],
    "tests": [{"trigger": "m.ParserTest::testNested", "source": "test:m.ParserTest.testNested()", "expects_exception": False,
               "assertions": ["assertion:m.ParserTest.testNested():3", "assertion:m.ParserTest.testNested():4"]}],
    "derived": {"m.Parser.parse(java.lang.String)": [{"kind": "ensures", "test": "m.ParserTest::testNested",
                                                     "evidence": ["assertion:m.ParserTest.testNested():4"]}]},
}
GOOD = "for the text \"a(b)\", the first child of the returned node is named \"b\""


def test_only_assertions_without_a_derived_clause_are_described():
    assert [(t["trigger"], todo) for t, todo in prose.unconverted(CONTEXT)] == [
        ("m.ParserTest::testNested", ["assertion:m.ParserTest.testNested():3"])]


def test_described_clauses_are_kept_only_when_the_check_finds_them_accurate(monkeypatch):
    described = {"clauses": [
        {"assertion": "assertion:m.ParserTest.testNested():3", "method": "m.Parser.parse(java.lang.String)", "kind": "ensures", "text": GOOD},
        {"assertion": "assertion:m.ParserTest.testNested():3", "method": "m.Parser.parse(java.lang.String)", "kind": "ensures",
         "text": "the child is named \"a\""},
        {"assertion": "assertion:m.ParserTest.testNested():3", "method": "m.Parser.parse(java.lang.String)", "kind": "ensures",
         "text": "ret.child(0).name() == \"b\""},                                            # code: refused before the check
        {"assertion": "assertion:m.ParserTest.testNested():3", "method": "m.Other.f()", "kind": "ensures", "text": "something"},
        {"assertion": "assertion:m.ParserTest.testNested():3", "method": "m.Parser.parse(java.lang.String)", "kind": "signals",
         "exception": "java.lang.IllegalStateException", "text": "always"},                 # the test expects a normal result
    ]}
    checked = {"verdicts": [{"index": 1, "verdict": "accurate"}, {"index": 2, "verdict": "inaccurate", "reason": "the test expects b"}]}
    answers = iter([json.dumps(described), json.dumps(checked)])
    seen = []
    monkeypatch.setattr(prose, "ask", lambda messages, model: (seen.append(messages[0]["content"]) or next(answers), {}))
    rows, logs = prose.derive(CONTEXT, "m")
    assert seen == [prose.DESCRIBE, prose.VERIFY]
    assert [r["text"] for r in rows["m.Parser.parse(java.lang.String)"]] == [GOOD]
    assert rows["m.Parser.parse(java.lang.String)"][0]["evidence"] == ["assertion:m.ParserTest.testNested():3", "test:m.ParserTest.testNested()"]
    assert logs[0]["describe"]["problems"] == ["written as code", "method is not a selected method",
                                               "signals needs a test that expects an exception and a fully qualified exception type"]


def test_a_kept_statement_becomes_a_natural_language_test_clause_that_passes_the_checks():
    row = {"assertion": "assertion:m.ParserTest.testNested():3", "method": "m.Parser.parse(java.lang.String)", "kind": "ensures",
           "text": GOOD, "evidence": ["assertion:m.ParserTest.testNested():3", "test:m.ParserTest.testNested()"]}
    result = {"spec": {"method": "m.Parser.parse(java.lang.String)", "insufficient_evidence": "no documentation"}, "evidence": {},
              "log": {"method": "m.Parser.parse(java.lang.String)", "status": "INSUFFICIENT_EVIDENCE"}}
    add_prose(result, [row])
    spec, links = result["spec"], result["evidence"]
    assert spec["ensures"] == [{"expr": GOOD, "checkable": False, "from-test": "assertion:m.ParserTest.testNested():3"}]
    assert result["log"]["status"] == "DERIVED_ONLY"
    assert problems(spec) == [] and evidence_problems(spec, links, CONTEXT) == []
    assert natural_problems("ensures", spec["ensures"][0], links["ensures[1]"], CONTEXT) == []
    det = {"status": "pass", "checks": {}, "runtime": {"outcome": "not_run"}}
    assert decide(det, None, False, "assertion:m.ParserTest.testNested():3", links["ensures[1]"])[0] == "kept"
    assert "written in words, not run" in status_line("ensures[1]", {"runtime": "not_run", "from_test": "assertion:m.ParserTest.testNested():3"})


def test_switched_off_it_asks_nothing(monkeypatch):
    monkeypatch.setattr(prose, "ENABLED", False)
    monkeypatch.setattr(prose, "ask", lambda *a: (_ for _ in ()).throw(AssertionError("asked")))
    assert prose.derive(CONTEXT, "m") == ({}, [])
