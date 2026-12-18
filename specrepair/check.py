"""Step 4.1 — deterministic checks of candidate specifications.

Per clause, in order:

- format:  the spec.py format checks and the clause-to-evidence mapping;
- syntax:  checkable texts parse as Java expressions;
- purity:  no assignments or increments inside a specification expression
           (calls with mutating names are only warned about);
- state:   entry clauses (`requires`, `signals.when`, `pre-ghost`) do not use
           the post-state (`ret`, post-ghost variables);
- logic:   obvious tautologies and contradictions (literal true/false,
           `a && !a`, `a || !a`, `x.equals(x)`, a `when` that already implies
           or excludes the internal condition, mutually exclusive requires).
           `x == x` / `x != x` are not flagged: for floating point they are
           the NaN test;
- context: the fragments compiled by javac in their real context, which
           decides variable scope, resolvable symbols and types. Entry clauses
           and pre-ghosts go into a synthetic method with the target's
           parameters next to the target method; `condition` and post-ghosts
           into a second one that also has `ret`; internal conditions into a
           copy of the anchored method, before or after the statement
           containing the anchor. javac errors on the inserted lines map back
           to clauses. A clause with errors is removed and the rest compiled
           again, because one error can stop javac before it checks the
           others. Nothing is executed.

Every check answers pass, fail, unknown (missing context prevents a decision,
e.g. no compiled checkout, or the inserted code could not be placed) or
skipped (`checkable: false` texts are natural language and left to the
assessor). Passing these checks is not evidence that a clause is correct.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any

from .source import PARSER, TYPE_DECLARATIONS, SourceIndex, walk
from .spec import EXIT_FIELDS, SUPPORTING_KINDS, _conjuncts, _conjuncts, _negate, _squash, _strip_parens, checkable, clauses, evidence_problems, java_expression, problems, text_of
from .tools import JAVAC_ENCODING, run

CHECKS = ("format", "syntax", "purity", "state", "logic", "tests", "context", "runtime")
RUNTIME_LOG = "org.specrepair.rt.Log"     # see runtime.py
JAVAC_TIMEOUT = 300
MUTATING = re.compile(r"^(add|addAll|remove|removeAll|retainAll|put|putAll|set[A-Z]\w*|clear|next|poll|pop|push|offer|append|insert|delete|"
                      r"increment\w*|decrement\w*|reset|close|write|read|flush|apply|run|call)$")
# javac errors on inserted lines that come from where or how the check was placed, not from the clause.
PLACEMENT_ERRORS = ("unreachable statement", "call to super must be first", "call to this must be first", "code too large",
                    "class var")
BLOCKLIKE = ("block", "constructor_body", "switch_block_statement_group")
BRANCH_FIELDS = ("body", "consequence", "alternative")
JUMPS = ("return_statement", "throw_statement", "break_statement", "continue_statement", "yield_statement")
COMMENTS = ("line_comment", "block_comment")
ERROR_LINE = re.compile(r"^(?P<file>.+?\.java):(?P<line>\d+): error: (?P<message>.*)$")
IMPORT = re.compile(r"^(static\s+)?[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)*(\.\*)?$")
WORD = re.compile(r"[\w$]")


# --- results ---------------------------------------------------------------

def result(status: str = "pass", problems: list[str] | None = None) -> dict:
    return {"status": status, "problems": list(problems or [])}


def overall(checks: dict) -> str:
    statuses = [checks[c]["status"] for c in CHECKS if c in checks]
    if "fail" in statuses:
        return "fail"
    if "unknown" in statuses:
        return "unknown"
    return "skipped" if "skipped" in statuses else "pass"


# --- names in Java fragments -------------------------------------------------

PREFIX, SUFFIX = "class __S { Object __f() { Object __v = (", "); return __v; } }"


def _same(a, b) -> bool:
    return a is not None and a.start_byte == b.start_byte and a.end_byte == b.end_byte


def _fragment(text: str, block: bool):
    source = ("class __S { void __f() {\n" + text + "\n} }") if block else (PREFIX + text + SUFFIX)
    data = source.encode()
    return data, PARSER.parse(data)


def names(text: str, block: bool = False) -> set[str]:
    """Simple names a fragment refers to (not members selected with '.')."""
    data, tree = _fragment(text, block)
    out = set()
    for n in walk(tree.root_node):
        if n.type != "identifier":
            continue
        p = n.parent
        if p is not None and ((p.type == "field_access" and _same(p.child_by_field_name("field"), n))
                              or (p.type == "method_invocation" and _same(p.child_by_field_name("name"), n))
                              or p.type == "method_reference" and not _same(p.named_children[0], n)):
            continue
        out.add(data[n.start_byte:n.end_byte].decode())
    return out - {"__S", "__f", "__v"}


def declared(text: str) -> set[str]:
    """Variables declared by ghost declarations."""
    data, tree = _fragment(text, True)
    return {data[n.child_by_field_name("name").start_byte:n.child_by_field_name("name").end_byte].decode()
            for n in walk(tree.root_node) if n.type == "variable_declarator" and n.child_by_field_name("name") is not None}


def code(text: str) -> str:
    """An expression on one line without comments (so it can be inserted as one line)."""
    data, tree = _fragment(text, False)
    cuts = sorted((n.start_byte, n.end_byte) for n in walk(tree.root_node) if n.type in COMMENTS)
    kept, position = [], 0
    for start, end in cuts:
        if start >= position:
            kept.append(data[position:start] + b" ")
            position = end
    kept.append(data[position:])
    source = b"".join(kept).decode()
    return " ".join(source[len(PREFIX):len(source) - len(SUFFIX)].split())


def mixed_precedence(text: str) -> bool:
    """Does an || have an unparenthesized && operand (`a && b || c`)? Often not the grouping the writer meant."""
    data, tree = _fragment(text, False)
    operator = lambda n: data[n.child_by_field_name("operator").start_byte:n.child_by_field_name("operator").end_byte].decode() \
        if n.type == "binary_expression" and n.child_by_field_name("operator") is not None else ""
    return any(operator(n) == "||" and any(operator(c) == "&&" for c in n.named_children) for n in walk(tree.root_node))


def _impurities(text: str) -> tuple[list[str], list[str]]:
    """(assignments/increments, calls with mutating names) in an expression."""
    data, tree = _fragment(text, False)
    bad, suspicious = [], []
    for n in walk(tree.root_node):
        fragment = data[n.start_byte:n.end_byte].decode()
        if n.type in ("assignment_expression", "update_expression"):
            bad.append(fragment)
        if n.type == "method_invocation":
            name = n.child_by_field_name("name")
            if name is not None and MUTATING.match(data[name.start_byte:name.end_byte].decode()):
                suspicious.append(fragment)
    return bad, suspicious


# --- clause texts --------------------------------------------------------------

def ghost(spec: dict, name: str) -> str:
    """A ghost field's text ('' when absent or not a string; the format check reports the latter)."""
    value = spec.get(name)
    return value if isinstance(value, str) else ""


def wellformed(field: str, clause: Any) -> bool:
    if field in ("signals", "internal-conditions"):
        return isinstance(clause, dict) and (field == "signals" or isinstance(clause.get("location"), dict))
    return isinstance(clause, (str, dict))


def texts(field: str, clause: Any) -> list[tuple[str, str]]:
    """(part, Java text) of a clause: expr for requires/condition, when/condition/binds otherwise."""
    if field in ("requires",) + EXIT_FIELDS:
        return [("expr", text_of(clause))]
    if not isinstance(clause, dict):
        return []
    if field == "signals":
        return [("when", java_text(clause.get("when", "")))]
    binds = clause.get("binds") if isinstance(clause.get("binds"), dict) else {}
    out = [("binds." + str(k), java_text(v)) for k, v in binds.items()]
    return out + [("when", java_text(clause.get("when", "true"))), ("condition", java_text(clause.get("condition", "")))]


def java_text(value: Any) -> str:
    """A clause value as Java text (YAML reads an unquoted `true` as a boolean)."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def used(field: str, clause: Any) -> set[str]:
    """Simple names used by a checkable clause."""
    return set().union(*[names(t) for _, t in texts(field, clause)]) if checkable(clause) else set()


def _attributed(found: list[str], where: str, cid: str) -> list[str]:
    prefix = where + ": "
    out = []
    for p in found:
        p = p[len(prefix):] if p.startswith(prefix) else p
        if p.startswith(cid + ":") or p.startswith(cid + " "):
            out.append(p)
    return out


# --- logic -----------------------------------------------------------------------

def _trivial(atom: str) -> bool | None:
    """True / False for an atom that is trivially so, else None.

    `x == x`, `x != x`, `x <= x` are left alone: their value depends on the
    type (NaN for float and double).
    """
    atom = _strip_parens(atom)
    if atom in ("true", "false"):
        return atom == "true"
    match = re.fullmatch(r"(.+)\.equals\((.+)\)", atom)
    if match and match.group(1) == match.group(2) and "(" not in match.group(1):
        return True
    return None


def _complementary(parts: list[str]) -> tuple[str, str] | None:
    squashed = [_strip_parens(p) for p in parts]
    for i, a in enumerate(squashed):
        for b in squashed[i + 1:]:
            if _negate(a) == b or _negate(b) == a:
                return a, b
    return None


BOUND = re.compile(r"^(?P<left>.+?)(?P<op><=|>=|==|!=|<|>)(?P<value>-?\d+(\.\d+)?)[lLfFdD]?$")
FLIPPED = re.compile(r"^(?P<value>-?\d+(\.\d+)?)[lLfFdD]?(?P<op><=|>=|==|!=|<|>)(?P<left>.+)$")
MIRROR = {"<": ">", ">": "<", "<=": ">=", ">=": "<=", "==": "==", "!=": "!="}


def _bound(atom: str) -> tuple[str, str, float] | None:
    """`x < 5` / `5 > x` -> ('x', '<', 5.0) for a comparison of an expression with a number literal."""
    atom = _strip_parens(atom)
    if "&&" in atom or "||" in atom or "?" in atom:
        return None
    match = BOUND.match(atom)
    if match and not match["left"].endswith(("<", ">", "=", "!")):
        return match["left"], match["op"], float(match["value"])
    match = FLIPPED.match(atom)
    if match and not match["left"].startswith(("<", ">", "=")):
        return match["left"], MIRROR[match["op"]], float(match["value"])
    return None


def conflict(atoms: list[str]) -> str:
    """Why a conjunction of comparisons with number literals cannot hold ('' if it can, as far as seen).

    Sound for floating point too: every comparison with NaN is false, so an
    empty range stays empty.
    """
    ranges: dict[str, dict] = {}
    for atom in atoms:
        bound = _bound(atom)
        if bound is None:
            continue
        left, op, value = bound
        r = ranges.setdefault(left, {"low": None, "high": None, "equal": set(), "unequal": set()})
        if op in (">", ">="):
            if r["low"] is None or value > r["low"][0] or (value == r["low"][0] and op == ">"):
                r["low"] = (value, op == ">")
        elif op in ("<", "<="):
            if r["high"] is None or value < r["high"][0] or (value == r["high"][0] and op == "<"):
                r["high"] = (value, op == "<")
        elif op == "==":
            r["equal"].add(value)
        else:
            r["unequal"].add(value)
    for left, r in ranges.items():
        low, high = r["low"], r["high"]
        if low and high and (low[0] > high[0] or (low[0] == high[0] and (low[1] or high[1]))):
            return "no value of " + left + " satisfies both bounds"
        if len(r["equal"]) > 1:
            return left + " cannot equal two different values"
        for value in r["equal"]:
            if value in r["unequal"] or (low and (value < low[0] or (value == low[0] and low[1]))) \
                    or (high and (value > high[0] or (value == high[0] and high[1]))):
                return left + " == " + str(value) + " is excluded by the other conditions"
    return ""


def truth(text: str) -> tuple[bool | None, str]:
    """Is an expression obviously always true / always false? (value, reason)"""
    disjuncts = _conjuncts(text, "||")
    if len(disjuncts) > 1:
        pair = _complementary(disjuncts)
        if pair:
            return True, "'" + pair[0] + "' || '" + pair[1] + "' is always true"
        if any(_trivial(d) is True for d in disjuncts):
            return True, "a disjunct is always true"
        return None, ""
    conjuncts = _conjuncts(text, "&&")
    pair = _complementary(conjuncts)
    if pair:
        return False, "'" + pair[0] + "' && '" + pair[1] + "' is always false"
    empty = conflict(conjuncts)
    if empty:
        return False, empty
    values = [_trivial(c) for c in conjuncts]
    if False in values:
        return False, "a conjunct is always false"
    if all(v is True for v in values):
        return True, "always true"
    return None, ""


def logic(spec: dict) -> dict[str, dict]:
    out = {}
    entries = [(cid, _strip_parens(_squash(text_of(c)))) for cid, f, c in clauses(spec) if f == "requires" and checkable(c)]
    for cid, field, clause in clauses(spec):
        if not checkable(clause):
            out[cid] = result("skipped")
            continue
        if not wellformed(field, clause):
            out[cid] = result("unknown", ["malformed clause"])
            continue
        found = []
        if field in ("requires",) + EXIT_FIELDS:
            value, reason = truth(text_of(clause))
            if value is not None:
                found.append(("tautology: " if value else "contradiction: ") + reason)
        if field == "requires":
            mine = _strip_parens(_squash(text_of(clause)))
            found += ["contradicts " + other + ": no caller can satisfy both" for other, expr in entries if other != cid and _negate(mine) == expr]
            if len(_conjuncts(mine, "||")) == 1:
                for other, expr in entries:
                    if other != cid and len(_conjuncts(expr, "||")) == 1 and not truth(expr)[0] is False:
                        empty = conflict(_conjuncts(mine) + _conjuncts(expr))
                        if empty and not conflict(_conjuncts(mine)):
                            found.append("contradicts " + other + ": " + empty)
        if field == "signals" and str(clause.get("when", "")).strip().strip("()").strip() != "false":
            # (`when: false` states that the exception must never occur; the test run checks it.)
            value, reason = truth(java_text(clause.get("when", "")))
            if value is False:
                found.append("contradiction: the exception condition can never hold (" + reason + ")")
        if field == "internal-conditions":
            when, condition = java_text(clause.get("when", "true")), java_text(clause.get("condition", ""))
            value, reason = truth(condition)
            if value is not None:
                found.append(("tautology: " if value else "contradiction: ") + reason)
            mine = _strip_parens(_squash(condition))
            if truth(when)[0] is False:
                found.append("contradiction: when can never hold")
            elif len(_conjuncts(when, "||")) == 1 and "?" not in when:
                guard = [_strip_parens(c) for c in _conjuncts(when)]
                if mine in guard:
                    found.append("tautology: when already implies the condition")
                elif _negate(mine) in guard:
                    found.append("contradiction: when excludes the condition")
                elif len(_conjuncts(mine, "||")) == 1 and conflict(guard + _conjuncts(mine)) and not conflict(_conjuncts(mine)):
                    found.append("contradiction: when excludes the condition (" + conflict(guard + _conjuncts(mine)) + ")")
        out[cid] = result("fail" if found else "pass", found)
    return out


# --- javac in context ---------------------------------------------------------------

@dataclass
class Unit:
    """Checks inserted into one source file and compiled together."""
    file: str
    insertions: list = field(default_factory=list)   # (offset, priority, sequence, [(line, tag)])
    clauses: set = field(default_factory=set)         # clause IDs whose texts are inserted here

    def add(self, offset: int, lines: list[tuple[str, Any]], priority: int = 0):
        """At equal offsets lower priority goes first (inner statements before outer ones)."""
        self.insertions.append((offset, priority, len(self.insertions), lines))


def render(text: str, insertions: list) -> tuple[str, dict[int, Any]]:
    """Apply insertions (each on lines of its own); return the text and line -> tag."""
    out, tags, position, line = [], {}, 0, 1
    for offset, _, _, lines in sorted(insertions, key=lambda i: (i[0], i[1], i[2])):
        chunk = text[position:offset]
        out.append(chunk + "\n")
        line += chunk.count("\n") + 1
        for content, tag in lines:
            out.append(content + "\n")
            if tag is not None:
                tags[line] = tag
            line += 1
        position = offset
    out.append(text[position:])
    return "".join(out), tags


def javac_errors(output: str) -> list[tuple[int, str]]:
    errors: list[list] = []
    for raw in output.splitlines():
        match = ERROR_LINE.match(raw)
        if match:
            errors.append([int(match["line"]), match["message"].strip()])
            continue
        stripped = " ".join(raw.split())
        if errors and stripped.startswith(("symbol:", "location:", "required:", "found:", "reason:")):
            errors[-1][1] += "; " + stripped
    return [(line, message) for line, message in errors]


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _statement(node) -> bool:
    if node.type.endswith("_statement") or node.type in ("local_variable_declaration", "explicit_constructor_invocation"):
        return True
    # A switch statement is a switch_expression placed directly in a block.
    return node.type == "switch_expression" and node.parent is not None and node.parent.type in BLOCKLIKE


def _rename(text: str, old: str, new: str) -> str:
    return re.sub(r"(?<![\w$.])" + re.escape(old) + r"(?![\w$])", new, text)


class Javac:
    """Compile-only checks of fragments in the context of a compiled checkout."""

    def __init__(self, javac: str, classpath: list[str], index: SourceIndex, work: Path):
        self.javac, self.classpath, self.index, self.work = javac, classpath, index, work
        self.baseline: dict[str, list] = {}
        self.runs = 0

    def compile(self, file: str, text: str) -> list[tuple[int, str]]:
        self.runs += 1
        directory = self.work / ("javac-" + str(self.runs))
        (directory / "classes").mkdir(parents=True, exist_ok=True)
        source = directory / Path(file).name
        source.write_bytes(text.encode("latin-1", errors="replace"))
        # English messages: error lines are recognised by "error:".
        proc = run([self.javac, "-J-Duser.language=en", "-J-Duser.country=US", "-encoding", JAVAC_ENCODING, "-proc:none", "-nowarn",
                    "-implicit:none", "-Xmaxerrs", "100000", "-d", str(directory / "classes"), "-cp", os.pathsep.join(self.classpath), str(source)],
                   cwd=directory, timeout=JAVAC_TIMEOUT)
        errors = javac_errors(proc.stdout + "\n" + proc.stderr)
        (directory / "javac-output.txt").write_text(proc.stdout + proc.stderr)
        if proc.returncode and not errors:
            raise RuntimeError("javac failed without error lines: " + (proc.stderr or proc.stdout)[-500:])
        return errors

    def source(self, file: str) -> str:
        # Latin-1 keeps tree-sitter byte offsets and string offsets identical.
        return Path(file).read_bytes().decode("latin-1")

    def compiles(self, file: str) -> list[tuple[int, str]]:
        if file not in self.baseline:
            self.baseline[file] = self.compile(file, self.source(file))
        return self.baseline[file]

    # Placement -----------------------------------------------------------------

    def _type_node(self, node):
        scope = node.parent
        while scope is not None and scope.type not in TYPE_DECLARATIONS + ("annotation_type_declaration", "object_creation_expression", "enum_constant"):
            scope = scope.parent
        return scope

    def entry_and_exit(self, spec: dict, unit: Unit, ghosts: dict[str, str]) -> str | None:
        """Synthetic methods next to the target; returns why they cannot be placed, if so."""
        method = self.index.methods.get(spec["method"])
        if method is None:
            return "method not found in the checkout"
        if method.name == "<clinit>":
            return "static initializers take no clauses that can be compiled"
        node, text = method.node, self.source(method.file)
        owner = self._type_node(node)
        if owner is None or owner.type == "annotation_type_declaration":
            return "declaring type not supported"
        piece = lambda n: text[n.start_byte:n.end_byte] if n is not None else ""
        static = "static" in method.modifiers
        modifiers = ("static " if static else "default ") if owner.type == "interface_declaration" else ("private static " if static else "private ")
        type_parameters = piece(node.child_by_field_name("type_parameters"))
        declared_parameters = node.child_by_field_name("parameters")
        # Rebuilt from the parameter nodes: comments inside the list must not end up on one line.
        parameters = [_one_line(piece(p)) for p in (declared_parameters.named_children if declared_parameters is not None else [])
                      if p.type in ("formal_parameter", "spread_parameter")]
        returns = "" if method.name == "<init>" else _one_line(piece(node.child_by_field_name("type")) + piece(node.child_by_field_name("dimensions")))
        harness = ("harness", spec["method"])
        lines_of = lambda section: [(line, (section, spec["method"])) for line in ghosts[section].splitlines() if line.strip()]
        entry, exit_ = [], []
        for cid, field_name, clause in clauses(spec):
            if field_name == "internal-conditions" or not checkable(clause) or cid not in unit.clauses:
                continue
            for part, expression in texts(field_name, clause):
                line = ("boolean __spec0_" + str(len(entry) + len(exit_)) + " = (" + code(expression) + ");", ("clause", cid, part))
                (exit_ if field_name in EXIT_FIELDS else entry).append(line)
        lines = []
        if entry or ghosts["pre-ghost"]:
            lines += [(modifiers + type_parameters + " void __spec0_entry(" + ", ".join(parameters) + ") throws Throwable {", harness)]
            lines += lines_of("pre-ghost") + entry + [("}", harness)]
        if exit_ or ghosts["post-ghost"]:
            with_ret = (([returns + " ret"] if returns and returns != "void" else []) + parameters)
            lines += [(modifiers + type_parameters + " void __spec0_exit(" + ", ".join(with_ret) + ") throws Throwable {", harness)]
            lines += lines_of("pre-ghost") + lines_of("post-ghost") + exit_ + [("}", harness)]
        if lines:
            unit.add(node.end_byte, lines)
        return None

    def resolve(self, name: str, file: Any = None) -> str:
        """The full signature for a location method given by simple name, Class.name or with simple parameter
        types, when exactly one method of the checkout (in `file`, if given) matches; otherwise `name` itself."""
        if name in self.index.methods:
            return name
        short = name.split("(")[0].strip()
        found = [s for s in self.index.methods if s.split("(")[0] == short or s.split("(")[0].endswith("." + short)]
        if len(found) > 1 and isinstance(file, str) and file.strip():
            wanted = file.strip().replace("\\", "/").lstrip("/")
            found = [s for s in found if str(self.index.methods[s].file).replace("\\", "/").endswith(wanted)] or found
        if len(found) > 1 and "(" in name:
            count = len([p for p in name.split("(", 1)[1].rstrip(")").split(",") if p.strip()])
            found = [s for s in found if len([p for p in s.split("(", 1)[1].rstrip(")").split(",") if p.strip()]) == count]
        return found[0] if len(found) == 1 else name

    def anchor(self, clause: dict) -> tuple[Any, int, int] | str:
        """(method, anchor start, anchor end) in the source text, or why it is not found.

        Matching ignores whitespace and comments and respects token boundaries.
        `occurrence` counts matches in the whole method; without it, `line`
        picks the first match on that line.
        """
        location = clause["location"]
        method = self.index.methods.get(location["method"])
        if method is None:
            return "location.method not found in the checkout"
        text = self.source(method.file)
        base = method.node.start_byte
        body = list(text[base:method.node.end_byte])
        for n in walk(method.node):
            if n.type in COMMENTS:
                body[n.start_byte - base:n.end_byte - base] = " " * (n.end_byte - n.start_byte)
        squashed, offsets = [], []
        for i, ch in enumerate(body):
            if not ch.isspace():
                squashed.append(ch)
                offsets.append(i)
        # The source is read as Latin-1; a non-ASCII anchor matches the file's UTF-8 bytes read that way.
        squashed, wanted = "".join(squashed), _squash(str(location["anchor"]).encode("utf-8").decode("latin-1"))
        spans, at = [], squashed.find(wanted) if wanted else -1
        while at >= 0:
            start, end = base + offsets[at], base + offsets[at + len(wanted) - 1] + 1
            splits = (WORD.match(text[start - 1]) and WORD.match(text[start])) or (end < len(text) and WORD.match(text[end - 1]) and WORD.match(text[end]))
            if not splits:
                spans.append((start, end))
            at = squashed.find(wanted, at + 1)
        if not spans:
            return "location.anchor does not occur in " + location["method"]
        if location.get("occurrence"):
            if location["occurrence"] > len(spans):
                return "location.occurrence " + str(location["occurrence"]) + " but the anchor occurs " + str(len(spans)) + " times"
            return (method,) + spans[location["occurrence"] - 1]
        if location.get("line"):
            on_line = [s for s in spans if text.count("\n", 0, s[0]) + 1 <= location["line"] <= text.count("\n", 0, s[1]) + 1]
            spans = on_line or spans
        return (method,) + spans[0]

    def scope(self, clause: dict) -> list[str] | None:
        """Parameters and local variables visible at an internal condition's anchor (None if the anchor is not found)."""
        found = self.anchor(clause)
        if isinstance(found, str):
            return None
        method, start, _ = found
        text = self.source(method.file)
        name_of = lambda n: text[n.start_byte:n.end_byte] if n is not None else None
        visible = list(method.parameters)
        for n in walk(method.node):
            if n.type == "variable_declarator" and n.parent is not None and n.parent.type == "local_variable_declaration":
                # A local is visible after its declaration, to the end of the enclosing block.
                block = n.parent.parent
                if n.end_byte <= start and block is not None and block.start_byte <= start < block.end_byte:
                    visible.append(name_of(n.child_by_field_name("name")))
            elif n.type in ("enhanced_for_statement", "catch_clause", "resource", "try_with_resources_statement", "for_statement", "lambda_expression") \
                    and n.start_byte <= start < n.end_byte:
                if n.type in ("enhanced_for_statement", "resource"):
                    visible.append(name_of(n.child_by_field_name("name")))
                elif n.type == "catch_clause":
                    parameter = next((c for c in n.named_children if c.type == "catch_formal_parameter"), None)
                    visible.append(name_of(parameter.child_by_field_name("name")) if parameter is not None else None)
                elif n.type == "for_statement":
                    init = n.child_by_field_name("init")
                    if init is not None and init.type == "local_variable_declaration":
                        visible += [name_of(d.child_by_field_name("name")) for d in init.named_children if d.type == "variable_declarator"]
                elif n.type == "lambda_expression":
                    parameters = n.child_by_field_name("parameters")
                    if parameters is not None:
                        visible += [name_of(p) if p.type == "identifier" else name_of(p.child_by_field_name("name"))
                                    for p in ([parameters] if parameters.type == "identifier" else parameters.named_children)]
        return list(dict.fromkeys(v for v in visible if v))

    def internal(self, cid: str, clause: dict, unit: Unit, number: int, types: dict[str, str] | None = None, probe: bool = False,
                 record: int | None = None) -> str | None:
        """Insert one internal condition at its anchor; returns why it cannot be placed, if so.

        `types` gives the declared type of each bound name (javac before 10 has
        no `var`); `probe` inserts only assignments of the bound expressions to
        java.lang.Void, whose errors name the expressions' types. `record` (the
        runtime check's clause number) evaluates the condition and logs the outcome.
        """
        found = self.anchor(clause)
        if isinstance(found, str):
            return found
        method, start, end = found
        statement = None
        for n in walk(method.node):
            if n.start_byte <= start and end <= n.end_byte and _statement(n):
                statement = n   # walk is pre-order: the last match is the innermost
        if statement is None:
            return "the anchor is not inside a statement of " + method.signature
        # Climb to a statement that sits in a block, or is the braceless body of a branch or loop.
        while statement.parent is not None and statement.parent.type not in BLOCKLIKE \
                and not any(_same(statement.parent.child_by_field_name(f), statement) for f in BRANCH_FIELDS):
            statement = statement.parent
            while statement.parent is not None and not _statement(statement):
                statement = statement.parent
        if statement.parent is None:
            return "no statement to attach the condition to"
        if statement.type == "explicit_constructor_invocation":
            return "conditions at an explicit constructor call cannot be placed"
        position = clause["location"].get("position")
        before = position == "before" or statement.type in JUMPS
        tag = lambda part: ("clause", cid, part)
        name = "__spec" + str(number)
        when, condition = code(java_text(clause.get("when", "true"))), code(java_text(clause.get("condition", "")))
        lines = [("{ try {", ("harness", cid))]
        binds = clause.get("binds") if isinstance(clause.get("binds"), dict) else {}
        for bound, expression in binds.items():
            # Own names, so a bound name may repeat a local of the method.
            local = name + "_" + str(bound)
            if probe:
                lines.append(("java.lang.Void " + local + " = (" + code(java_text(expression)) + ");", ("probe", cid, str(bound))))
                continue
            declared_type = (types or {}).get(str(bound), "var")
            lines.append((declared_type + " " + local + " = (" + code(java_text(expression)) + ");", tag("binds." + str(bound))))
            when, condition = _rename(when, str(bound), local), _rename(condition, str(bound), local)
        if record is not None:
            # Evaluated only where `when` holds, with nested checks off (RUNTIME_LOG.begin), never changing the program.
            lines[0] = ("{ if (" + RUNTIME_LOG + ".begin()) { try {", ("harness", cid))
            lines.append(("if (" + when + ") " + RUNTIME_LOG + ".check(" + str(record) + ", (" + condition + "));", tag("condition")))
            lines.append(("} catch (Throwable " + name + "_t) { " + RUNTIME_LOG + ".error(" + str(record) + "); } finally { "
                          + RUNTIME_LOG + ".end(); } } }", ("harness", cid)))
        else:
            if not probe:
                lines.append(("boolean " + name + "_when = (" + when + ");", tag("when")))
                lines.append(("boolean " + name + "_condition = (" + condition + ");", tag("condition")))
            lines.append(("} catch (Throwable " + name + "_t) { } }", ("harness", cid)))
        wrap = statement.parent.type not in BLOCKLIKE
        # At a shared offset, the inner statement's insertions go first.
        opening, closing = -statement.end_byte, -statement.start_byte
        if before:
            unit.add(statement.start_byte, ([("{", ("harness", cid))] if wrap else []) + lines, opening)
            if wrap:
                unit.add(statement.end_byte, [("}", ("harness", cid))], closing)
        else:
            if wrap:
                unit.add(statement.start_byte, [("{", ("harness", cid))], opening)
            unit.add(statement.end_byte, lines + ([("}", ("harness", cid))] if wrap else []), closing)
        return None

    def version(self) -> int:
        """javac's major version (8 for 1.8); 0 if unknown."""
        if not hasattr(self, "_version"):
            try:
                proc = run([self.javac, "-version"], cwd=self.work if self.work.exists() else Path("."), timeout=60)
                match = re.search(r"javac (\d+)(?:\.(\d+))?", proc.stdout + proc.stderr)
                self._version = (int(match.group(2)) if match.group(1) == "1" else int(match.group(1))) if match else 0
            except Exception:
                self._version = 0
        return self._version

    def bind_types(self, cid: str, clause: dict, number: int) -> dict[str, str]:
        """Types of the bound expressions, for javac without `var`: assign each to Void and read the error."""
        located = self.index.methods.get(clause["location"].get("method"))
        if located is None or self.compiles(located.file):
            return {}
        unit = Unit(located.file)
        if self.internal(cid, clause, unit, number, probe=True):
            return {}
        text, tags = render(self.source(located.file), unit.insertions)
        types = {}
        for line, message in self.compile(located.file, text):
            tag = tags.get(line)
            match = re.match(r"incompatible types: (.+?) cannot be converted to (java\.lang\.)?Void", message)
            if tag and tag[0] == "probe" and match:
                found = match.group(1).strip()
                # Captured, intersection, anonymous and null types cannot be written in source.
                types[tag[2]] = "Object" if re.search(r"CAP#|INT#|<anonymous|<null>|<nulltype>", found) else found
        binds = clause.get("binds") if isinstance(clause.get("binds"), dict) else {}
        return {str(b): types.get(str(b), "Object") for b in binds}

    # Checking -------------------------------------------------------------------------

    def _place(self, spec: dict, include: set[str], ghosts: dict[str, str], out: dict) -> dict[str, Unit]:
        """Units for the clauses in `include`; placement failures go to `out` and leave `include`."""
        units: dict[str, Unit] = {}
        method_ids = {cid for cid, f, c in clauses(spec) if cid in include and f != "internal-conditions"}
        if method_ids or ghosts["pre-ghost"] or ghosts["post-ghost"]:
            method = self.index.methods.get(spec["method"])
            why = "method not found in the checkout" if method is None else None
            if method is not None:
                unit = units.setdefault(method.file, Unit(method.file))
                unit.clauses |= method_ids
                why = self.entry_and_exit(spec, unit, ghosts)
                if why:
                    unit.clauses -= method_ids
            if why:
                out.update({cid: result("unknown", [why]) for cid in method_ids})
                include -= method_ids
        for number, (cid, field_name, clause) in enumerate(clauses(spec), 1):
            if field_name != "internal-conditions" or cid not in include:
                continue
            located = self.index.methods.get(clause["location"].get("method"))
            if located is None:
                out[cid] = result("fail", ["location.method " + str(clause["location"].get("method")) + " does not exist in the checkout"])
                include.discard(cid)
                continue
            unit = units.setdefault(located.file, Unit(located.file))
            types = None
            if clause.get("binds") and 0 < self.version() < 10:
                types = self.bind_types(cid, clause, number)
            why = self.internal(cid, clause, unit, number, types)
            if why:
                # A missing anchor is a wrong location; other placement limits are ours.
                out[cid] = result("fail" if "does not occur" in why or "occurrence" in why else "unknown", [why])
                include.discard(cid)
            else:
                unit.clauses.add(cid)
        return units

    def check(self, spec: dict, candidates: set[str]) -> tuple[dict[str, dict], list[str]]:
        """Context results for the clause IDs in `candidates`, and spec-level problems (imports, ghosts)."""
        out: dict[str, dict] = {}
        include = set(candidates)
        problems_of = {"pre-ghost": set(), "post-ghost": set(), "import": set()}
        ghosts = {k: ghost(spec, k) for k in ("pre-ghost", "post-ghost")}
        # A syntax error stops javac before it checks anything else, so ghosts and imports are parsed first.
        for k, body in ghosts.items():
            if body and _fragment(body, True)[1].root_node.has_error:
                problems_of[k].add("not valid Java declarations")
                ghosts[k] = ""
        imports = []
        for line in ghost(spec, "import").splitlines():
            name = line.strip().removeprefix("import").strip().rstrip(";").strip()
            if not name:
                continue
            if IMPORT.match(name):
                imports.append("import " + name + ";")
            else:
                problems_of["import"].add("not an import: " + line.strip())
        # One error can keep javac from reporting others: drop clauses with errors and compile the rest again.
        for _ in range(len(include) + 1):
            units = self._place(spec, include, ghosts, out)
            tentative, failed = {}, False
            for file, unit in units.items():
                if not unit.clauses and not unit.insertions:
                    continue
                baseline = self.compiles(file)
                if baseline:
                    tentative.update({cid: result("unknown", ["the unmodified file does not compile on its own: " + baseline[0][1]]) for cid in unit.clauses})
                    continue
                if imports:
                    unit.add(self._import_offset(file), [(line, ("import", spec["method"])) for line in imports])
                text, tags = render(self.source(file), unit.insertions)
                own: dict[str, list[str]] = {}
                placement: dict[str, list[str]] = {}
                elsewhere = []
                for line, message in self.compile(file, text):
                    tag = tags.get(line)
                    if tag is None:
                        elsewhere.append(message)
                    elif tag[0] == "clause" and not any(p in message for p in PLACEMENT_ERRORS):
                        own.setdefault(tag[1], []).append(tag[2] + ": " + message)
                    elif tag[0] in ("clause", "harness"):
                        placement.setdefault(tag[1] if tag[1] in unit.clauses else "*", []).append(message)
                    else:
                        problems_of[tag[0]].add(message)
                for cid, messages in own.items():
                    out[cid] = result("fail", sorted(set(messages)))
                    include.discard(cid)
                    failed = True
                for cid in unit.clauses - set(own):
                    if elsewhere or "*" in placement:
                        tentative[cid] = result("unknown", ["the inserted checks broke the surrounding code: " + (elsewhere or placement["*"])[0]])
                    elif cid in placement:
                        tentative[cid] = result("unknown", ["the check could not be placed: " + placement[cid][0]])
                    else:
                        tentative[cid] = result("pass")
            if not failed:
                out.update(tentative)
                break
        # Clauses using ghost variables whose declarations do not compile fail with them.
        notes, broken = [], set()
        if problems_of["pre-ghost"]:
            broken |= declared(ghost(spec, "pre-ghost"))
            notes.append("pre-ghost does not compile: " + "; ".join(sorted(problems_of["pre-ghost"])))
        if problems_of["post-ghost"] or (broken and names(ghost(spec, "post-ghost"), True) & broken):
            broken |= declared(ghost(spec, "post-ghost"))
            notes.append("post-ghost does not compile: " + "; ".join(sorted(problems_of["post-ghost"]) or ["uses a broken pre-ghost"]))
        if problems_of["import"]:
            notes.append("import does not compile: " + "; ".join(sorted(problems_of["import"])))
        for cid, field_name, clause in clauses(spec):
            if cid in candidates and out.get(cid, {}).get("status") == "pass" and used(field_name, clause) & broken:
                out[cid] = result("fail", ["uses ghost variables whose declarations do not compile: " + ", ".join(sorted(used(field_name, clause) & broken))])
        return out, notes

    def _import_offset(self, file: str) -> int:
        data = self.source(file).encode("latin-1")
        tree = PARSER.parse(data)
        offset = 0
        for n in tree.root_node.named_children:
            if n.type in ("package_declaration", "import_declaration"):
                offset = n.end_byte
        return offset


# --- Java pitfalls -----------------------------------------------------------------

def identity_with_new(text: str) -> list[str]:
    """`x == new T(...)` / `!=`: identity with a fresh object, never true (false); the clause meant equals."""
    data, tree = _fragment(text, False)
    found = []
    for n in walk(tree.root_node):
        if n.type != "binary_expression":
            continue
        operator = n.child_by_field_name("operator")
        sides = (n.child_by_field_name("left"), n.child_by_field_name("right"))
        if operator is not None and data[operator.start_byte:operator.end_byte] in (b"==", b"!=") \
                and any(s is not None and s.type == "object_creation_expression" for s in sides):
            found.append("'" + data[n.start_byte:n.end_byte].decode(errors="replace")[:80] + "' compares identity with a newly created "
                         "object, which never holds; compare values with equals")
    return found


# --- natural-language clauses ----------------------------------------------------

CODE_LIKE = re.compile(r"==|!=|&&|\|\||;|[{}]|/\*|//|\bforall\b|\bexists\b|\\forall|\\exists")
CONTENT_WORD = re.compile(r"[A-Za-z]{3,}")
COMMON_WORDS = {"the", "and", "for", "not", "any", "are", "its", "ret", "this", "that", "with", "when", "then", "from", "must", "should", "will", "have", "does", "each", "into", "only",
                "true", "false", "value", "method", "returns", "return", "returned", "result", "given", "which", "their", "there"}


LITERAL = r"(-?\d[\w.]*|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)+'|true|false|null)"


def parameters(signature: str, context: dict | None) -> set[str]:
    """Parameter names of a selected method, from its declaration in context.json."""
    entry = next((m for m in (context or {}).get("methods", []) if m.get("method") == signature), None)
    declaration = str((entry or {}).get("declaration") or "")
    inside = declaration[declaration.find("(") + 1:declaration.rfind(")")] if "(" in declaration else ""
    while re.search(r"<[^<>]*>", inside):
        inside = re.sub(r"<[^<>]*>", "", inside)
    return {re.findall(r"[A-Za-z_$][\w$]*", p)[-1] for p in inside.split(",") if re.findall(r"[A-Za-z_$][\w$]*", p)}


def conjoined_inputs(field_name: str, clause: Any, params: set[str]) -> list[str]:
    """An exit clause that joins fixed parameter values and a result with && ("x == 2 && ret == 5") claims that every
    call has those inputs; what was meant is an implication."""
    if field_name not in EXIT_FIELDS or not params or not checkable(clause):
        return []
    parts = _conjuncts(text_of(clause))
    if len(parts) < 2:
        return []
    fixed = [p for p in parts if any(re.fullmatch(r"\(?" + pattern + r"\)?", p) for pattern in (
        r"([A-Za-z_$][\w$]*)==" + LITERAL, LITERAL + r"==([A-Za-z_$][\w$]*)", r"([A-Za-z_$][\w$]*)\.equals\(" + LITERAL + r"\)"))
             and set(re.findall(r"[A-Za-z_$][\w$]*", p)) & params]
    results = [p for p in parts if re.search(r"\bret\b", p)]
    if fixed and results:
        return ["joins fixed inputs (" + ", ".join(fixed[:3]) + ") and the result with &&, which claims every call has those inputs; "
                "write the implication !(" + " && ".join(fixed[:3]) + ") || <result>"]
    return []


def natural_problems(field_name: str, clause: Any, refs: list[str], context: dict | None) -> list[str]:
    """Why a `checkable: false` clause is not a documented natural-language condition ([] if it is one).

    Such a clause skips every other check, so it must say something (not `true`), be prose rather than code or
    formal notation (code should be a checkable Java expression), and share wording with the documentation it cites.
    """
    if not isinstance(clause, dict):
        return []
    text = str(clause.get("when", "")) if field_name == "signals" else \
        str(clause.get("condition", "")) if field_name == "internal-conditions" else text_of(clause)
    stripped = text.strip().strip(".").strip()
    if not stripped or stripped.lower() in ("true", "false", "none", "n/a"):
        return ["checkable: false with no condition ('" + stripped + "'): say what the documentation or test requires, or leave the clause out"]
    if CODE_LIKE.search(stripped):
        return ["checkable: false but written as code or formal notation: write it as a Java expression (checkable) or quote the "
                "documentation's wording"]
    if context is None:
        return []
    documents = {e["id"]: e for e in context.get("evidence", []) if e.get("kind") in SUPPORTING_KINDS}
    cited = " ".join(documents[r]["text"] for r in refs if r in documents)
    words = {w.lower() for w in CONTENT_WORD.findall(stripped)} - COMMON_WORDS
    if cited and words and not words & {w.lower() for w in CONTENT_WORD.findall(cited)}:
        return ["checkable: false but shares no wording with the documentation or test it cites: quote or paraphrase it"]
    return []


# --- method bodies -------------------------------------------------------------

THROW_ONLY = re.compile(r"^\{\s*throw\b[^;]*;\s*\}$", re.S)


def always_throws(signature: str, context: dict | None, javac: "Javac | None") -> bool:
    """Is the method body a single throw statement (so a signals clause with `when: true` can be right)?"""
    body = None
    method = javac.index.methods.get(signature) if javac is not None else None
    if method is not None and method.node.child_by_field_name("body") is not None:
        node = method.node.child_by_field_name("body")
        body = method.data[node.start_byte:node.end_byte].decode(errors="replace")
    elif context is not None:
        entry = next((m for m in context.get("methods", []) if m["method"] == signature), None)
        code_id = (entry or {}).get("evidence", {}).get("code")
        text = next((e["text"] for e in context.get("evidence", []) if e["id"] == code_id), "")
        body = text[text.find("{"):] if "{" in text else None
    if body is None:
        return False
    body = re.sub(r"//[^\n]*|/\*.*?\*/", "", body, flags=re.S).strip()
    return bool(THROW_ONLY.match(body))


# --- failing tests -------------------------------------------------------------

def test_conflicts(field_name: str, cites: list[str], context: dict | None, clause: Any = None) -> list[str]:
    """A signals clause resting on a failing test that expects a normal result: that test cannot support an exceptional exit.
    Only a first reading: when the tests run, attach_runtime keeps the conflict only if that test's input meets `when`.
    A clause whose `when` is false (the exception must never occur) agrees with a normal result."""
    if field_name != "signals" or not context:
        return []
    if isinstance(clause, dict) and str(clause.get("when", "")).strip().strip("()").strip() == "false":
        return []
    found = []
    for test in context.get("tests", []):
        if test.get("expects_exception") is not False:     # unknown (older contexts) or expects one
            continue
        own = {test.get("failure"), test.get("source"), *test.get("assertions", []), *test.get("helpers", [])} - {None}
        if own & set(cites):
            found.append("cites failing test " + test["trigger"] + ", which expects a normal result, not an exception; "
                         "an exception there may be the bug itself")
    return found


# --- all checks ---------------------------------------------------------------

def check_spec(spec: dict, links: dict | None, context: dict | None, javac: Javac | None, unavailable: str = "") -> dict:
    """Deterministic results for one method spec: {clauses: {id: {status, checks, warnings}}, notes}."""
    where = str(spec.get("method", "?"))
    if "insufficient_evidence" in spec:
        return {"clauses": {}, "notes": problems(spec)}
    if javac is not None:
        # Models often name the location method briefly ("renderWrappedText"); use the full signature when it is unique.
        for _, field_name, clause in clauses(spec):
            location = clause.get("location") if field_name == "internal-conditions" and isinstance(clause, dict) else None
            if isinstance(location, dict) and isinstance(location.get("method"), str):
                location["method"] = javac.resolve(location["method"], location.get("file"))
    found = problems(spec)
    linked = evidence_problems(spec, links or {}, context) if links is not None else []
    logical = logic(spec)
    for cid, field_name, clause in clauses(spec):
        if field_name == "signals" and checkable(clause) and wellformed(field_name, clause) \
                and truth(java_text(clause.get("when", "true")))[0] is True and not always_throws(spec["method"], context, javac):
            row = logical.setdefault(cid, result("pass"))
            row["status"] = "fail"
            row["problems"].append("when is always true: the method would have to throw on every call, but its body does not "
                                   "always throw; give the input condition under which the exception is required")
    post = {"ret"} | declared(ghost(spec, "post-ghost"))
    out: dict[str, dict] = {}
    seen: dict[str, str] = {}
    for cid, field_name, clause in clauses(spec):
        checks = {"format": result("pass", _attributed(found, where, cid) + _attributed(linked, where, cid))}
        key = field_name + json.dumps(clause, sort_keys=True, default=str)
        if key in seen:
            checks["format"]["problems"].append("duplicate of " + seen[key])
        seen.setdefault(key, cid)
        if checks["format"]["problems"]:
            checks["format"]["status"] = "fail"
        conflicts = test_conflicts(field_name, (links or {}).get(cid, []), context, clause)
        checks["tests"] = result("fail" if conflicts else "pass", conflicts)
        if not checkable(clause):
            checks.update({c: result("skipped") for c in ("syntax", "purity", "state", "context")})
            wrong = natural_problems(field_name, clause, (links or {}).get(cid, []), context)
            checks["logic"] = result("fail" if wrong else "skipped", wrong)
            out[cid] = {"checks": checks, "warnings": []}
            continue
        if not wellformed(field_name, clause):
            checks.update({c: result("unknown", ["malformed clause"]) for c in ("syntax", "purity", "state", "logic")})
            out[cid] = {"checks": checks, "warnings": []}
            continue
        bad_syntax = [part + ": not a Java expression" for part, text in texts(field_name, clause) if text.strip() and not java_expression(text)]
        checks["syntax"] = result("fail" if bad_syntax else "pass", bad_syntax)
        warnings, impure, state = [], [], []
        if not bad_syntax:
            for part, text in texts(field_name, clause):
                if part.startswith("binds."):
                    continue
                assignments, suspicious = _impurities(text)
                impure += [part + ": assignment or increment '" + a + "' in a specification expression" for a in assignments]
                warnings += [part + ": '" + s + "' may have side effects" for s in suspicious]
                if mixed_precedence(text):
                    warnings.append(part + ": mixes && and || without parentheses; && binds tighter, check the grouping")
            if field_name in ("requires", "signals") and used(field_name, clause) & post:
                state.append("evaluated at method entry but uses post-state " + ", ".join(sorted(used(field_name, clause) & post)))
        checks["purity"] = result("fail" if impure else "pass", impure)
        checks["state"] = result("fail" if state else "pass", state)
        checks["logic"] = logical.get(cid, result("pass"))
        identity = [p for part, text in texts(field_name, clause) if not part.startswith("binds.") for p in identity_with_new(text)]
        if identity:
            checks["logic"] = result("fail", checks["logic"]["problems"] + identity)
        shape = conjoined_inputs(field_name, clause, parameters(spec["method"], context))
        if shape:
            checks["logic"] = result("fail", checks["logic"]["problems"] + shape)
        out[cid] = {"checks": checks, "warnings": warnings}
    notes = [p[len(where) + 2:] if p.startswith(where + ": ") else p for p in found
             if not any(p[len(where) + 2:].startswith((cid + ":", cid + " ")) for cid in out)]
    pre_ghost = ghost(spec, "pre-ghost")
    if pre_ghost:
        late = names(pre_ghost, True) & post
        if late:
            notes.append("pre-ghost is evaluated at method entry but uses post-state " + ", ".join(sorted(late)))
            pre = declared(pre_ghost)
            for cid, field_name, clause in clauses(spec):
                state = out[cid]["checks"]["state"]
                if state["status"] == "pass" and wellformed(field_name, clause) and used(field_name, clause) & pre:
                    state["status"] = "fail"
                    state["problems"].append("uses a pre-ghost that reads post-state " + ", ".join(sorted(late)))
    # Context: only clauses that are well formed and syntactically valid are compiled.
    ready = {cid for cid, r in out.items() if all(r["checks"][c]["status"] == "pass" for c in ("format", "syntax"))}
    for cid, r in out.items():
        if "context" in r["checks"]:
            continue
        if cid not in ready:
            r["checks"]["context"] = result("unknown", ["not compiled: an earlier check failed"])
        elif javac is None:
            r["checks"]["context"] = result("unknown", ["scope, symbols and types not checked: " + (unavailable or "no compiled checkout")])
    if javac is not None and ready:
        try:
            context_results, context_notes = javac.check(spec, ready)
        except Exception as exc:          # a broken tool run must not decide clauses
            context_results, context_notes = {cid: result("unknown", ["javac check failed: " + str(exc)[:300]]) for cid in ready}, []
        notes += context_notes
        for cid in ready:
            out[cid]["checks"]["context"] = context_results.get(cid, result("unknown", ["no javac result"]))
        # An unknown name: say which names are visible there, so the next round can pick one.
        for cid, field_name, clause in clauses(spec):
            context_check = out.get(cid, {}).get("checks", {}).get("context", {})
            method = javac.index.methods.get(spec["method"])
            if field_name != "internal-conditions" and method is not None and context_check.get("status") == "fail" \
                    and any("cannot find symbol" in p for p in context_check["problems"]):
                context_check["problems"].append("visible here: parameters " + (", ".join(method.parameters) or "(none)")
                                                 + (", ret" if field_name in EXIT_FIELDS and method.return_type not in ("void", "") else "")
                                                 + ", ghost variables, and the fields and methods of " + method.owner
                                                 + " (see the declaring type outline)")
            if field_name == "internal-conditions" and context_check.get("status") == "fail" \
                    and any("cannot find symbol" in p for p in context_check["problems"]):
                try:
                    visible = javac.scope(clause)
                except Exception:
                    visible = None
                if visible is not None:
                    context_check["problems"].insert(0, "visible at the anchor: " + (", ".join(visible) or "no parameters or locals")
                                                     + " (plus fields, and names bound in binds)")
    for r in out.values():
        r["status"] = overall(r["checks"])
    return {"clauses": out, "notes": notes}
