"""Step 2 — collect generation inputs for the selected methods.

One structured context file per bug (`context.json`). Every item of evidence
gets an ID and its source location. IDs only link generated clauses,
assessment results and evidence; they do not establish correctness.

Buggy implementations are included as structural context and labelled so: the
code under repair is not an authoritative description of correct behaviour.
"""
from __future__ import annotations

from pathlib import Path
import re

from .defects4j import Checkout, stack_frames
from .examples import derive, test_methods
from .source import Method, SourceIndex, source_digest, walk
from .tools import save

SCHEMA_VERSION = "1.0"
ASSERTIONS = ("assertEquals", "assertArrayEquals", "assertTrue", "assertFalse", "assertNull", "assertNotNull",
              "assertSame", "assertNotSame", "assertThat", "fail", "assertThrows")


class Evidence:
    """Evidence store; IDs are stable strings derived from the item kind and location."""

    def __init__(self):
        self.items: dict[str, dict] = {}

    def add(self, kind: str, key: str, text: str, file: str = "", start: int | None = None, end: int | None = None, note: str = "") -> str:
        eid = kind + ":" + key
        if eid not in self.items:
            self.items[eid] = {"id": eid, "kind": kind, "text": text, "file": file, "start_line": start, "end_line": end}
            if note:
                self.items[eid]["note"] = note
        return eid


def comments(method: Method) -> list[dict]:
    """Line and block comments inside a method body, with their lines."""
    found = []
    for node in walk(method.node):
        if node.type in ("line_comment", "block_comment"):
            found.append({"line": node.start_point.row + 1, "text": method.data[node.start_byte:node.end_byte].decode(errors="replace").strip()})
    return found


def calls_in(method: Method, index: SourceIndex) -> list[str]:
    """Project methods whose names are invoked in the body (best effort, by name)."""
    names = set()
    for node in walk(method.node):
        if node.type == "method_invocation":
            name = node.child_by_field_name("name")
            if name is not None:
                names.add(method.data[name.start_byte:name.end_byte].decode())
    return sorted(m.signature for m in index.methods.values() if m.name in names and m.owner == method.owner and m.signature != method.signature)


def assertions(test: Method) -> list[dict]:
    found = []
    for node in walk(test.node):
        if node.type != "method_invocation":
            continue
        name = node.child_by_field_name("name")
        name = test.data[name.start_byte:name.end_byte].decode() if name is not None else ""
        if name in ASSERTIONS:
            found.append({"line": node.start_point.row + 1, "text": test.data[node.start_byte:node.end_byte].decode(errors="replace")})
    return found


LITERALS = ("decimal_integer_literal", "hex_integer_literal", "octal_integer_literal", "binary_integer_literal",
            "decimal_floating_point_literal", "hex_floating_point_literal", "string_literal", "character_literal",
            "true", "false", "null_literal", "class_literal")
COMPOSITES = ("unary_expression", "binary_expression", "parenthesized_expression", "cast_expression",
              "object_creation_expression", "array_creation_expression", "array_initializer", "argument_list")
TYPE_NODES = ("type_identifier", "scoped_type_identifier", "generic_type", "integral_type", "floating_point_type",
              "boolean_type", "array_type", "dimensions")
CONSTANT_NAME = re.compile(r"[A-Z][A-Z0-9_]*$")
EQUALITY_ASSERTIONS = ("assertEquals", "assertArrayEquals", "assertSame")
EXPECTED_ACTUAL = re.compile(r"expected:\s*<(.*)> but was:\s*<(.*)>", re.S)
EXPECTS_EXCEPTION = re.compile(r"@Test\s*\([^)]*\bexpected\s*=|\bassertThrows\b|\bExpectedException\b")


def _text(method: Method, node) -> str:
    return method.data[node.start_byte:node.end_byte].decode(errors="replace")


def constant(method: Method, node) -> bool:
    """Is an expression a fixed value: a literal, a constant field (INF, Double.NaN) or built only from those?"""
    if node.type in LITERALS:
        return True
    if node.type == "identifier":
        return bool(CONSTANT_NAME.match(_text(method, node)))
    if node.type == "field_access":
        field = node.child_by_field_name("field")
        return field is not None and _text(method, field)[:1].isupper()
    if node.type in COMPOSITES:
        return all(constant(method, c) for c in node.named_children if c.type not in TYPE_NODES and c.type not in ("line_comment", "block_comment"))
    return False


def expectation(method: Method, line: int, message: str) -> dict | None:
    """What a failed equality assertion at `line` requires, read from its code rather than from the message labels.

    JUnit labels the message by argument order (expected first). When the expected
    argument is computed and the actual one is a constant, the arguments are swapped
    and so are the message's expected/actual values.
    """
    for node in walk(method.node):
        if node.type != "method_invocation" or not node.start_point.row + 1 <= line <= node.end_point.row + 1:
            continue
        name = node.child_by_field_name("name")
        arguments = node.child_by_field_name("arguments")
        if name is None or arguments is None or _text(method, name) not in EQUALITY_ASSERTIONS:
            continue
        args = [a for a in arguments.named_children if a.type not in ("line_comment", "block_comment")]
        if len(args) == 4 or (len(args) == 3 and args[0].type == "string_literal"):
            args = args[1:]           # message first
        if len(args) < 2:
            continue
        expected, actual = args[0], args[1]
        swapped = constant(method, actual) and not constant(method, expected)
        out = {"assertion": " ".join(_text(method, node).split()), "line": node.start_point.row + 1,
               "required": _text(method, actual if swapped else expected), "computed": _text(method, expected if swapped else actual),
               "swapped": swapped}
        values = EXPECTED_ACTUAL.search(message or "")
        if values:
            first, second = values.group(1), values.group(2)
            out["required_value"], out["computed_value"] = (second, first) if swapped else (first, second)
        return out
    return None


def expects_exception(test: Method, line: int | None = None) -> bool:
    """Does the test expect an exception (expected=, assertThrows, ExpectedException, or try { ... fail() } catch)?

    With the failing `line`, only a try { ... fail() } catch around that line counts (in the try body, or in a
    catch block that checks the exception it caught): other parts of the test may expect exceptions while the
    failed assertion expects a result.
    """
    if EXPECTS_EXCEPTION.search(test.source):       # the source includes the method's annotations
        return True
    for node in walk(test.node):
        if node.type not in ("try_statement", "try_with_resources_statement"):
            continue
        body = node.child_by_field_name("body")
        catches = [c for c in node.named_children if c.type == "catch_clause"]
        if body is None or not catches or not re.search(r"\bfail\s*\(", _text(test, body)):
            continue
        if line is None or any(n.start_point.row + 1 <= line <= n.end_point.row + 1 for n in [body] + catches):
            return True
    return False


MAX_FIELD_TEXT = 200      # characters of one field declaration (long initializers are cut)
MAX_FIELDS = 60            # instance fields first, then static ones
MAX_METHODS = 80           # method declarations in a class outline


def field_line(declaration: str) -> str:
    return declaration if len(declaration) <= MAX_FIELD_TEXT else declaration[:MAX_FIELD_TEXT] + " ...;"


def type_context(info, ev: Evidence, index: SourceIndex) -> dict:
    """Class header, Javadoc, fields and supertypes of a declaring type."""
    fields = [{"name": f["name"], "type": f["type"], "modifiers": f["modifiers"], "line": f["line"]} for f in info.fields]
    ordered = sorted(info.fields, key=lambda f: ("static" in f["modifiers"], f["line"]))
    shown = list(dict.fromkeys(field_line(f["declaration"]) for f in ordered))[:MAX_FIELDS]
    omitted = len(set(f["declaration"] for f in info.fields)) - len(shown)
    # Method declarations, so clauses call only methods that exist.
    members = [m for m in index.methods.values() if m.owner == info.name and m.name not in ("<init>", "<clinit>")]
    declarations = list(dict.fromkeys(" ".join(m.declaration.split()) + ";" for m in sorted(members, key=lambda m: m.start)))
    header = (info.declaration + " {\n" + "\n".join("  " + d for d in shown)
              + ("\n  // " + str(omitted) + " more field declarations omitted" if omitted > 0 else "")
              + "".join("\n  " + d for d in declarations[:MAX_METHODS])
              + ("\n  // " + str(len(declarations) - MAX_METHODS) + " more methods omitted" if len(declarations) > MAX_METHODS else "")
              + "\n  ...\n}")
    eid = ev.add("class", info.name, (info.javadoc + "\n" if info.javadoc else "") + header, index.relative(info.file), info.start)
    supertypes = []
    for name in ([info.superclass] if info.superclass else []) + info.interfaces:
        parent = index.types.get(name)
        if parent is None:
            supertypes.append({"type": name, "in_project": False})
            continue
        members = [m.declaration for m in index.methods.values() if m.owner == name]
        pid = ev.add("type-outline", name, (parent.javadoc + "\n" if parent.javadoc else "") + parent.declaration + " {\n"
                     + "\n".join("  " + d + ";" for d in members) + "\n}", index.relative(parent.file), parent.start)
        supertypes.append({"type": name, "in_project": True, "evidence": pid})
    return {"type": info.name, "kind": info.kind, "evidence": eid, "fields": fields, "supertypes": supertypes}


def method_entry(method: Method, selection: dict, index: SourceIndex, ev: Evidence, related: dict) -> dict:
    location = index.relative(method.file)
    code_id = ev.add("code", method.signature, method.source, location, method.start, method.end,
                     note="Buggy implementation under repair: structural context, not a description of correct behaviour.")
    entry = {"method": method.signature, "bytecode": method.bytecode_signature, "file": location,
             "start_line": method.start, "end_line": method.end, "declaration": method.declaration,
             "parameters": method.parameters, "return_type": method.return_type, "modifiers": method.modifiers,
             "selection": {k: selection[k] for k in ("rank", "executed", "distance", "reasons", "lines", "test_classes") if k in selection},
             "evidence": {"code": code_id}}
    if method.javadoc:
        entry["evidence"]["doc"] = ev.add("doc", method.signature, method.javadoc, location, method.start)
    inline = comments(method)
    if inline:
        entry["evidence"]["comments"] = ev.add("comments", method.signature, "\n".join("line " + str(c["line"]) + ": " + c["text"] for c in inline),
                                               location, method.start, method.end,
                                               note="Comments describe states or intent; they are not specifications by themselves.")
    info = index.types.get(method.owner)
    if info is not None:
        entry["declaring_type"] = type_context(info, ev, index)
    entry["callers"] = sorted(r["from"] for r in related if r["to"] == method.signature and r["kind"] == "calls")
    entry["callees"] = sorted(set(r["to"] for r in related if r["from"] == method.signature and r["kind"] == "calls") | set(calls_in(method, index)))
    entry["dependencies"] = [r for r in related if r["kind"] != "calls" and method.signature in (r["from"], r["to"])]
    # Overridden or implemented methods: their contract documentation applies.
    overridden = []
    for name in ([info.superclass] if info and info.superclass else []) + (info.interfaces if info else []):
        for parent in index.lookup(name, method.name):
            if list(parent.parameters.values()) == list(method.parameters.values()):
                pid = ev.add("doc" if parent.javadoc else "code", parent.signature, parent.javadoc or parent.declaration, index.relative(parent.file), parent.start,
                             note="Contract inherited from " + parent.owner + "; where it differs from " + method.owner
                                  + "'s own documentation or the tests, those describe this method")
                overridden.append({"method": parent.signature, "evidence": pid})
    if overridden:
        entry["overrides"] = overridden
    # Context fields of the previous (informal-plan) system, located from the selected method instead of
    # from ground-truth buggy lines: other overloads, and peer methods of the same shape (e.g. subtract and
    # multiply for add(Complex)), which show the class's pattern for similar operations.
    for key, kind, related_methods in (("siblings", "sibling", siblings(method, index)), ("peers", "peer", peers(method, index))):
        if related_methods:
            entry[key] = [{"method": m.signature, "evidence": ev.add(kind, m.signature, ((m.javadoc + "\n") if m.javadoc else "") + m.source,
                                                                     index.relative(m.file), m.start, m.end)} for m in related_methods]
    return entry


MAX_RELATED = 3          # siblings and peers per method, as in the previous system
MAX_PEER_LINES = 60


def siblings(method: Method, index: SourceIndex) -> list[Method]:
    """Other overloads of the method in the same class."""
    if method.name in ("<init>", "<clinit>"):
        return []
    found = [m for m in index.methods.values() if m.owner == method.owner and m.name == method.name and m.signature != method.signature]
    return sorted(found, key=lambda m: m.start)[:MAX_RELATED]


def peers(method: Method, index: SourceIndex) -> list[Method]:
    """Short methods of the same class with the same return type and parameter types but another name."""
    if method.name in ("<init>", "<clinit>"):
        return []
    shape = (method.return_type, list(method.parameters.values()))
    found = [m for m in index.methods.values()
             if m.owner == method.owner and m.name not in (method.name, "<init>", "<clinit>")
             and (m.return_type, list(m.parameters.values())) == shape and m.end - m.start < MAX_PEER_LINES]
    return sorted(found, key=lambda m: m.start)[:MAX_RELATED]


# What the previous system collected, and where it is here (ground-truth fields are left out on purpose).
PREVIOUS_SYSTEM_FIELDS = {
    "javadoc": "evidence kind doc",
    "method_body": "evidence kind code",
    "class_header": "evidence kind class (declaring type outline with fields)",
    "sibling_methods": "evidence kind sibling (methods[].siblings)",
    "peer_methods": "evidence kind peer (methods[].peers)",
    "test_source": "evidence kind test",
    "test_failure / runtime_test_failure / trigger_tests_content": "evidence kind failure",
    "buggy_lines_info / code_window / extra_methods / localization_info / buggy_methods_text":
        "not collected: derived from ground-truth buggy lines",
}


def derived_clauses(co: Checkout, index: SourceIndex, ev: Evidence, selected: list[str], triggers: list[str]) -> dict[str, list[dict]]:
    """Clauses that test assertions state about the selected methods (examples.py), each linked to its assertion.

    Failing tests, then the other tests of their classes and of test classes named after the selected methods'
    classes (FooTest, TestFoo)."""
    classes = list(dict.fromkeys(t.split("::")[0] for t in triggers))
    for signature in selected:
        method = index.methods.get(signature)
        if method is None:
            continue
        package, _, simple = method.binary_owner.split("$")[0].rpartition(".")
        for name in ((package + "." if package else "") + simple + "Test", (package + "." if package else "") + "Test" + simple):
            info = index.types.get(name)
            if info is not None and str(info.file).startswith(str(co.test_root)) and name not in classes:
                classes.append(name)
    passing = [t for t in test_methods(index, classes) if t not in triggers]
    rows = derive(index, selected, [(t, True) for t in triggers] + [(t, False) for t in passing])
    for method_rows in rows.values():
        for row in method_rows:
            row["evidence"] = [ev.add("assertion", row["test_method"] + ":" + str(row["line"]), row["assertion"], row["file"], row["line"])]
    return rows


def collect(co: Checkout, methods: dict, output: Path) -> dict:
    """Build `context.json` from Step 1's `methods.json`."""
    index = SourceIndex(co.roots)
    ev = Evidence()
    related = methods.get("relationships", [])
    entries = []
    for selection in methods.get("selected", []):
        method = index.methods.get(selection["method"])
        if method is not None:
            entries.append(method_entry(method, selection, index, ev, related))

    tests = []
    for record in methods.get("tests", []):
        trigger = record["trigger"]
        test_class, test_name = trigger.split("::")
        trace = co.failures.get(trigger, "")
        test = {"trigger": trigger, "status": record.get("status")}
        if trace:
            test["failure"] = ev.add("failure", trigger, trace[:12000])
        found = [m for m in index.lookup(test_class, test_name) if not m.parameters]
        if found:
            m = found[0]
            location = index.relative(m.file)
            test["source"] = ev.add("test", m.signature, m.source, location, m.start, m.end)
            test["assertions"] = [ev.add("assertion", m.signature + ":" + str(a["line"]), a["text"], location, a["line"]) for a in assertions(m)]
        # Test helpers on the failing stack (e.g. inherited assertion helpers).
        helpers = []
        for owner, name, file, line in stack_frames(trace):
            helper = index.at(file, line, owner)
            if helper is None or helper.signature == (found[0].signature if found else "") or not helper.file.startswith(str(co.test_root)):
                continue
            hid = ev.add("test-helper", helper.signature, helper.source, index.relative(helper.file), helper.start, helper.end)
            if hid not in helpers:
                helpers.append(hid)
                # The failing assertion is often inside a helper.
                for a in assertions(helper):
                    aid = ev.add("assertion", helper.signature + ":" + str(a["line"]), a["text"], index.relative(helper.file), a["line"])
                    if aid not in test.setdefault("assertions", []):
                        test["assertions"].append(aid)
        if helpers:
            test["helpers"] = helpers
        if record.get("location"):
            loc = record["location"]
            test["failure_location"] = {k: loc[k] for k in ("kind", "exception", "method", "line", "message") if k in loc}
            test["failure_location"]["note"] = "Where the failure is observed; not an assumed bug location."
            at = index.methods.get(loc.get("method") or "") or (found[0] if found else None)
            if at is not None and loc.get("line"):
                read = expectation(at, loc["line"], loc.get("message", ""))
                if read:
                    test["expectation"] = read
        if found:
            loc = record.get("location") or {}
            test["expects_exception"] = expects_exception(found[0], loc.get("line") if loc.get("method") == found[0].signature else None)
        tests.append(test)

    derived = derived_clauses(co, index, ev, [e["method"] for e in entries], [t["trigger"] for t in tests])

    previous_artifacts = {"fields": PREVIOUS_SYSTEM_FIELDS,
                          "note": "The previous system's context fields, collected per selected method; its informal plan itself is not an input."}

    context = {"schema_version": SCHEMA_VERSION, "bug_id": co.bug_id,
               "source": {"workspace": str(co.workspace), "roots": [str(Path(r).relative_to(co.workspace)) for r in co.roots],
                          "digest": source_digest(co.roots), "file_paths": "relative to the source root containing them"},
               "selection": {"status": methods.get("status"), "limits": methods.get("limits"), "note": methods.get("note")},
               "methods": entries, "tests": tests, "relationships": related, "previous_system": previous_artifacts,
               "derived": derived,
               "evidence": list(ev.items.values()),
               "notes": ["Evidence IDs are bookkeeping links, not correctness claims.",
                         "Buggy implementations are structural context, not authoritative descriptions of correct behaviour."]}
    save(output / "context.json", context)
    return context
