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


MAX_FIELD_TEXT = 200       # characters of one field declaration (long initializers are cut)
MAX_FIELDS = 60            # instance fields first, then static ones


def field_line(declaration: str) -> str:
    return declaration if len(declaration) <= MAX_FIELD_TEXT else declaration[:MAX_FIELD_TEXT] + " ...;"


def type_context(info, ev: Evidence, index: SourceIndex) -> dict:
    """Class header, Javadoc, fields and supertypes of a declaring type."""
    fields = [{"name": f["name"], "type": f["type"], "modifiers": f["modifiers"], "line": f["line"]} for f in info.fields]
    ordered = sorted(info.fields, key=lambda f: ("static" in f["modifiers"], f["line"]))
    shown = list(dict.fromkeys(field_line(f["declaration"]) for f in ordered))[:MAX_FIELDS]
    omitted = len(set(f["declaration"] for f in info.fields)) - len(shown)
    header = (info.declaration + " {\n" + "\n".join("  " + d for d in shown)
              + ("\n  // " + str(omitted) + " more field declarations omitted" if omitted > 0 else "") + "\n  ...\n}")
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
             "selection": {k: selection[k] for k in ("rank", "executed", "distance", "reasons", "lines")},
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
                pid = ev.add("doc" if parent.javadoc else "code", parent.signature, parent.javadoc or parent.declaration, index.relative(parent.file), parent.start)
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
        tests.append(test)

    previous_artifacts = {"fields": PREVIOUS_SYSTEM_FIELDS,
                          "note": "The previous system's context fields, collected per selected method; its informal plan itself is not an input."}

    context = {"schema_version": SCHEMA_VERSION, "bug_id": co.bug_id,
               "source": {"workspace": str(co.workspace), "roots": [str(Path(r).relative_to(co.workspace)) for r in co.roots],
                          "digest": source_digest(co.roots), "file_paths": "relative to the source root containing them"},
               "selection": {"status": methods.get("status"), "limits": methods.get("limits"), "note": methods.get("note")},
               "methods": entries, "tests": tests, "relationships": related, "previous_system": previous_artifacts,
               "evidence": list(ev.items.values()),
               "notes": ["Evidence IDs are bookkeeping links, not correctness claims.",
                         "Buggy implementations are structural context, not authoritative descriptions of correct behaviour."]}
    save(output / "context.json", context)
    return context
