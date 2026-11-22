"""Specification format (shared by Steps 3-5): parsing and format checks.

One YAML document per method in the four-field format of arXiv:2507.10182
(`import`, `pre-ghost`, `post-ghost`, `condition`) extended with `requires`,
`internal-conditions` and `signals`, plus three additions:

- `binds` on an internal condition names the value of an expression in the
  anchor (e.g. an unnamed call result) so `when`/`condition` can refer to it;
- `checkable: false` marks a clause whose text is a documented natural-language
  condition; deterministic checks skip it and the assessor judges it;
- `insufficient_evidence: <reason>` replaces the whole spec of a method when the
  evidence supports no clause (the backend then falls back to normal inputs);
- `ensures`: further conditions after a normal return, like `condition`. Step 3
  writes here the clauses derived mechanically from test assertions (each with
  `from-test`, the assertion it restates), so they never compete with the
  model's own condition.

Clause IDs are positional (`requires[1]`, `condition`, `ensures[1]`, `internal[1]`,
`signals[1]`) unless a clause gives its own `id`. Evidence links live in a
separate mapping: method -> clause ID -> evidence IDs from context.json.

These are format checks only. Parsing Java fragments in context, symbol and
type resolution, and the LLM assessment belong to Step 4 (check.py, assess.py).
"""
from __future__ import annotations

import re
from typing import Any

import yaml

CLAUSE_FIELDS = ("requires", "condition", "ensures", "internal-conditions", "signals")
EXIT_FIELDS = ("condition", "ensures")          # evaluated after a normal return
FIELDS = ("method", "import", "requires", "pre-ghost", "post-ghost", "condition", "ensures", "internal-conditions", "signals",
          "insufficient_evidence")
IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*$")
TYPE_NAME = re.compile(r"[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)*$")
JAVA_KEYWORDS = set("""abstract assert boolean break byte case catch char class const continue default do double else enum extends
final finally float for goto if implements import instanceof int interface long native new package private protected public return
short static strictfp super switch synchronized this throw throws transient try void volatile while true false null var""".split())
# Evidence that documents intended behaviour (code is structural context only).
DOCUMENTING_KINDS = ("doc", "class", "type-outline")
# Evidence of what the tests expect (the failing tests' source, helpers, assertions and failure output).
TEST_KINDS = ("test", "test-helper", "assertion", "failure")
# Either one can support a clause that no test run checks (e.g. a natural-language clause).
SUPPORTING_KINDS = DOCUMENTING_KINDS + TEST_KINDS


def java_expression(text: str) -> bool:
    """Does `text` parse as one Java expression? (tree-sitter; syntax only)"""
    from .source import PARSER
    source = ("class X { Object f() { Object v = (" + text + "); return v; } }").encode()
    tree = PARSER.parse(source)
    return bool(text.strip()) and not tree.root_node.has_error


def java_problems(spec: dict) -> list[str]:
    """Checkable clause texts that are not Java expressions."""
    out = []
    for cid, field, clause in clauses(spec):
        if not checkable(clause):
            continue
        texts = [("", text_of(clause))] if field in ("condition", "ensures", "requires") else []
        if field == "signals":
            texts = [("when: ", str(clause.get("when", "")))]
        if field == "internal-conditions":
            texts = [("when: ", str(clause.get("when", "true"))), ("condition: ", str(clause.get("condition", "")))]
        out += [cid + ": " + label + "not a Java boolean expression; write Java or mark the clause checkable: false" for label, t in texts if t and not java_expression(t)]
    return [str(spec.get("method", "?")) + ": " + p for p in out]


def load(text: str) -> list[dict]:
    """All method specs in a (multi-document) YAML text."""
    return [d for d in yaml.safe_load_all(text) if d is not None]


def clauses(spec: dict) -> list[tuple[str, str, Any]]:
    """(clause ID, field, clause) for every clause of one method spec."""
    result = []
    for i, item in enumerate(spec.get("requires") or [], 1):
        result.append((_id(item, "requires[%d]" % i), "requires", item))
    if spec.get("condition") not in (None, "", {}):
        result.append(("condition", "condition", spec["condition"]))
    for i, item in enumerate(spec.get("ensures") or [], 1):
        result.append((_id(item, "ensures[%d]" % i), "ensures", item))
    for i, item in enumerate(spec.get("internal-conditions") or [], 1):
        result.append((_id(item, "internal[%d]" % i), "internal-conditions", item))
    for i, item in enumerate(spec.get("signals") or [], 1):
        result.append((_id(item, "signals[%d]" % i), "signals", item))
    return result


def text_of(clause: Any) -> str:
    """The expression text of a clause (condition and requires may be plain strings)."""
    if isinstance(clause, str):
        return clause
    if isinstance(clause, dict):
        return str(clause.get("expr", clause.get("condition", "")))
    return ""


def from_test(clause: Any) -> str:
    """The assertion a clause was derived from ("" for a generated clause)."""
    return str(clause.get("from-test") or "") if isinstance(clause, dict) else ""


def checkable(clause: Any) -> bool:
    return not (isinstance(clause, dict) and clause.get("checkable") is False)


def problems(spec: Any) -> list[str]:
    """Format violations of one method spec; empty when well-formed."""
    if not isinstance(spec, dict):
        return ["spec must be a mapping"]
    out = ["unknown field " + repr(k) for k in spec if k not in FIELDS]
    if not _text(spec.get("method")):
        out.append("method: required")
    where = str(spec.get("method", "?"))
    if "insufficient_evidence" in spec:
        if not _text(spec["insufficient_evidence"]):
            out.append("insufficient_evidence: give the reason")
        present = [k for k in FIELDS if k not in ("method", "insufficient_evidence") and spec.get(k) not in (None, "", [])]
        if present:
            out.append("insufficient_evidence excludes other fields, found " + ", ".join(present))
        return [where + ": " + p for p in out]
    for name in ("import", "pre-ghost", "post-ghost"):
        if spec.get(name) is not None and not isinstance(spec[name], str):
            out.append(name + ": must be a string")
    for field in ("requires", "ensures", "internal-conditions", "signals"):
        if spec.get(field) is not None and not isinstance(spec[field], list):
            out.append(field + ": must be a list")
    if any("must be" in p for p in out):
        return [where + ": " + p for p in out]
    if not clauses(spec):
        out.append("no clause: give requires, condition, internal-conditions or signals, or insufficient_evidence")
    ids = [cid for cid, _, _ in clauses(spec)]
    out += ["duplicate clause id " + repr(c) for c in sorted(set(ids)) if ids.count(c) > 1]
    for cid, field, clause in clauses(spec):
        out += [cid + ": " + p for p in _clause_problems(field, clause)]
    out += _signals_vs_requires(spec)
    return [where + ": " + p for p in out]


def evidence_problems(spec: dict, links: dict, context: dict | None = None) -> list[str]:
    """Check one spec's clause-to-evidence mapping (and, given context.json, its IDs)."""
    where = str(spec.get("method", "?"))
    known = {e["id"]: e for e in context.get("evidence", [])} if context else None
    out = []
    if context is not None and where not in {m["method"] for m in context.get("methods", [])}:
        out.append("method is not among the selected methods of context.json")
    ids = {cid: clause for cid, _, clause in clauses(spec)}
    if "insufficient_evidence" in spec:
        ids = {"insufficient_evidence": None}
    out += [repr(c) + ": evidence for an unknown clause" for c in links if c not in ids]
    for cid, clause in ids.items():
        refs = links.get(cid) or []
        if not refs:
            out.append(cid + ": no evidence linked")
        if known is not None:
            out += [cid + ": unknown evidence id " + repr(r) for r in refs if r not in known]
        if clause is not None and not checkable(clause) and not any(r.split(":", 1)[0] in SUPPORTING_KINDS for r in refs):
            out.append(cid + ": checkable: false needs documentation or test evidence (" + "/".join(SUPPORTING_KINDS) + ")")
    return [where + ": " + p for p in out]


def _clause_problems(field: str, clause: Any) -> list[str]:
    if field in ("condition", "requires"):
        if isinstance(clause, str):
            return [] if clause.strip() else ["empty"]
        if not isinstance(clause, dict):
            return ["must be a string or a mapping with expr (and checkable)"]
        return _keys(clause, {"id", "expr", "checkable"}) + ([] if _text(clause.get("expr")) else ["expr: required"]) + _flag(clause)
    if field == "ensures":
        if isinstance(clause, str):
            return [] if clause.strip() else ["empty"]
        if not isinstance(clause, dict):
            return ["must be a string or a mapping with expr (and checkable, from-test)"]
        return _keys(clause, {"id", "expr", "checkable", "from-test"}) + ([] if _text(clause.get("expr")) else ["expr: required"]) + _flag(clause)
    if not isinstance(clause, dict):
        return ["must be a mapping"]
    if field == "signals":
        out = _keys(clause, {"id", "exception", "when", "checkable", "from-test"}) + _flag(clause)
        if not TYPE_NAME.match(str(clause.get("exception", ""))):
            out.append("exception: a Java type name is required")
        if not _text(clause.get("when")):
            out.append("when: required (the input condition under which the exception is required)")
        return out
    out = _keys(clause, {"id", "location", "binds", "when", "condition", "checkable"}) + _flag(clause)
    location = clause.get("location")
    if not isinstance(location, dict):
        return out + ["location: required mapping"]
    out += ["location." + p for p in _keys(location, {"file", "method", "anchor", "position", "line", "occurrence"})]
    out += ["location." + k + ": required" for k in ("file", "method", "anchor") if not _text(location.get(k))]
    if location.get("position") not in ("before", "after"):
        out.append("location.position: before or after")
    for k in ("line", "occurrence"):
        if k in location and not (isinstance(location[k], int) and location[k] >= 1):
            out.append("location." + k + ": positive integer")
    if not _text(clause.get("condition")):
        out.append("condition: required")
    if "when" in clause and not _text(clause["when"]):
        out.append("when: non-empty string (or omit for true)")
    binds = clause.get("binds")
    if binds is not None:
        if not isinstance(binds, dict) or not binds:
            return out + ["binds: mapping name -> expression of the anchor"]
        if location.get("position") != "after":
            out.append("binds: needs position after (the value exists once the anchor is evaluated)")
        anchor = _squash(location.get("anchor", ""))
        for name, expression in binds.items():
            if not (isinstance(name, str) and IDENTIFIER.match(name)) or name in JAVA_KEYWORDS or name == "ret":
                out.append("binds: invalid name " + repr(name))
            if not _text(expression) or _squash(expression) not in anchor:
                out.append("binds." + str(name) + ": expression must occur in the anchor")
    return out


def _signals_vs_requires(spec: dict) -> list[str]:
    """A requires that excludes a signalled input makes the signals clause dead.

    Only the syntactic case: a requires clause that negates one conjunct of a
    signals condition. Anything subtler is left to Step 4.
    """
    out = []
    requires = [(cid, _squash(text_of(c))) for cid, f, c in clauses(spec) if f == "requires" and checkable(c)]
    for cid, field, clause in clauses(spec):
        if field != "signals" or not checkable(clause):
            continue
        for atom in _conjuncts(str(clause.get("when", ""))):
            for rid, expr in requires:
                if expr == _negate(atom):
                    out.append(rid + " excludes inputs that " + cid + " says must throw " + str(clause.get("exception")))
    return out


def _conjuncts(text: str, op: str = "&&") -> list[str]:
    """Top-level operands of `op` (&& or ||), squashed."""
    text = _strip_parens(_squash(text))
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and text.startswith(op, i):
            parts.append(text[start:i])
            start = i + 2
    return [_strip_parens(p) for p in parts + [text[start:]]]


def _negate(atom: str) -> str:
    if atom.startswith("!") and not atom.startswith("!="):
        return _strip_parens(atom[1:])
    for a, b in (("==", "!="), ("!=", "=="), (">=", "<"), ("<=", ">"), (">", "<="), ("<", ">=")):
        left, op, right = atom.partition(a)
        if op and "&&" not in atom and "||" not in atom and not left.endswith(("=", "!", "<", ">")) and not right.startswith("="):
            return left + b + right
    return "!(" + atom + ")"


def _strip_parens(text: str) -> str:
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for i, ch in enumerate(text):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and i < len(text) - 1:
                return text
        text = text[1:-1]
    return text


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", str(text))


def _id(item: Any, default: str) -> str:
    return str(item["id"]) if isinstance(item, dict) and item.get("id") else default


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _keys(mapping: dict, allowed: set) -> list[str]:
    return ["unknown key " + repr(k) for k in mapping if k not in allowed]


def _flag(clause: dict) -> list[str]:
    return [] if clause.get("checkable", True) in (True, False) else ["checkable: true or false"]
