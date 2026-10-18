"""Java source index: methods, constructors, classes, fields and Javadoc.

Built from the real syntax tree (tree-sitter). Methods are identified by
``owner.name(param types)`` and by their JVM bytecode signature (the form WALA
and JaCoCo report), so analysis results map back to source text exactly.
Constructors use the name ``<init>``, as in bytecode.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any

import tree_sitter_java
from tree_sitter import Language, Parser

PARSER = Parser(Language(tree_sitter_java.language()))
PRIMITIVES = {"void": "V", "boolean": "Z", "byte": "B", "char": "C", "short": "S", "int": "I", "long": "J", "float": "F", "double": "D"}
JDK_CLASSES = frozenset(Path(__file__).with_name("jdk11-classes.txt").read_text().split())
TYPE_DECLARATIONS = ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration")


def walk(node):
    yield node
    for child in node.named_children:
        yield from walk(child)


def source_digest(roots) -> str:
    files = {}
    for i, root in enumerate(roots):
        path = Path(root)
        for file in sorted(path.rglob("*.java")):
            files[str(i) + "/" + str(file.relative_to(path))] = hashlib.sha256(file.read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


@dataclass
class Method:
    signature: str            # owner.name(qualified param types); <init> for constructors
    bytecode_signature: str   # binary.owner.name(descriptor)return
    name: str
    owner: str                # dotted owner, nested classes joined with '.'
    binary_owner: str         # nested classes joined with '$'
    file: str
    start: int
    end: int
    parameters: dict[str, str]
    return_type: str
    modifiers: list[str]
    source: str
    javadoc: str
    node: Any = field(repr=False)
    data: bytes = field(repr=False)

    @property
    def declaration(self) -> str:
        """Header without the body."""
        if self.name == "<clinit>":
            return "static { ... }"
        body = self.node.child_by_field_name("body")
        end = body.start_byte if body is not None else self.node.end_byte
        return " ".join(self.data[self.node.start_byte:end].decode(errors="replace").split())


@dataclass
class TypeInfo:
    name: str                 # dotted
    binary_name: str
    kind: str                 # class / interface / enum / record
    file: str
    start: int
    declaration: str          # header text, e.g. "public final class X extends Y implements Z"
    javadoc: str
    fields: list[dict[str, Any]]
    superclass: str | None
    interfaces: list[str]


class SourceIndex:
    def __init__(self, roots: list[str]):
        self.roots = [str(Path(r).resolve()) for r in roots]
        self.methods: dict[str, Method] = {}
        self.by_bytecode: dict[str, Method] = {}
        self.types: dict[str, TypeInfo] = {}
        self.errors: list[str] = []
        # Names resolve against the real compilation scope: nested types of the
        # enclosing classes, explicit imports, same-package types, on-demand
        # imports, java.lang. Collect every declared (incl. nested) type first.
        self.declared: set[str] = set()
        files = sorted({p.resolve() for root in self.roots for p in Path(root).rglob("*.java")})
        trees = {}
        for path in files:
            data = path.read_bytes()
            tree = PARSER.parse(data)
            trees[path] = (data, tree)
            package = next((data[n.start_byte:n.end_byte].decode().removeprefix("package").strip(" ;\n")
                            for n in tree.root_node.named_children if n.type == "package_declaration"), "")
            for n in walk(tree.root_node):
                if n.type in TYPE_DECLARATIONS:
                    names, scope = [], n
                    while scope is not None:
                        if scope.type in TYPE_DECLARATIONS:
                            names.append(data[scope.child_by_field_name("name").start_byte:scope.child_by_field_name("name").end_byte].decode())
                        scope = scope.parent
                    self.declared.add(".".join(filter(None, [package] + list(reversed(names)))))
        for path in files:
            self._read(path, *trees[path])

    def _read(self, path: Path, data: bytes, tree):
        if tree.root_node.has_error:
            self.errors.append(str(path))
        text = lambda n: data[n.start_byte:n.end_byte].decode(errors="replace") if n is not None else ""
        package, imports, wildcards = "", {}, []
        for n in tree.root_node.named_children:
            if n.type == "package_declaration":
                package = text(n).removeprefix("package").strip(" ;\n")
            if n.type == "import_declaration":
                name = text(n).removeprefix("import").strip(" ;\n")
                if name.startswith("static "):
                    continue
                if name.endswith(".*"):
                    wildcards.append(name[:-2])
                else:
                    imports[name.rsplit(".", 1)[-1]] = name

        def qualify(t, variables=None, context=()):
            """Fully qualified dotted name of type text `t`.

            `context` lists the enclosing type names (outermost first) of the
            use site; nested types of those, and their own nested types, are
            in scope before imports.
            """
            variables = variables or {}
            t = re.sub(r"<.*>", "", t).replace("...", "[]").strip()
            t = re.sub(r"@\w+(\([^)]*\))?\s*", "", t).replace("final ", "").strip()
            suffix = "[]" * t.count("[]")
            base = t.replace("[]", "").strip()
            if base in variables:
                return variables[base] + suffix
            if base in PRIMITIVES:
                return base + suffix
            head, _, rest = base.partition(".")
            prefix = (package + ".") if package else ""
            # Enclosing classes, innermost first: Outer.Inner.X, Outer.X.
            for depth in range(len(context), 0, -1):
                candidate = prefix + ".".join(list(context[:depth]) + [head])
                if candidate in self.declared:
                    return candidate + ("." + rest if rest else "") + suffix
            if head in imports:
                return imports[head] + ("." + rest if rest else "") + suffix
            if prefix + head in self.declared:
                return prefix + base + suffix
            for scope in wildcards:
                if scope + "." + head in self.declared or scope + "." + head in JDK_CLASSES:
                    return scope + "." + base + suffix
            if "java.lang." + head in JDK_CLASSES:
                return "java.lang." + base + suffix
            if rest:  # already qualified (package.Type)
                return base + suffix
            return prefix + base + suffix

        def binary_name(dotted):
            """Binary name: nested type separators become '$'."""
            parts = dotted.split(".")
            for split in range(1, len(parts)):
                outer = ".".join(parts[:split])
                if outer in self.declared:
                    return outer + "$" + "$".join(parts[split:])
            return dotted

        def descriptor(t):
            arrays = "[" * t.count("[]")
            base = t.replace("[]", "")
            return arrays + PRIMITIVES.get(base, "L" + binary_name(base).replace(".", "/") + ";")

        def javadoc_before(node):
            sibling = node.prev_named_sibling
            if sibling is not None and sibling.type == "block_comment" and text(sibling).startswith("/**"):
                return text(sibling)
            return ""

        def enclosing_types(node):
            names = []
            parent = node.parent
            while parent is not None:
                if parent.type in TYPE_DECLARATIONS:
                    names.append(text(parent.child_by_field_name("name")))
                parent = parent.parent
            return list(reversed(names))

        def context_of(node):
            return tuple(enclosing_types(node))

        def type_variables(node):
            variables, chain, scope = {}, [], node
            while scope is not None:
                chain.append(scope)
                scope = scope.parent
            for scope in reversed(chain):  # inner declarations shadow outer ones
                declared = scope.child_by_field_name("type_parameters")
                for parameter in declared.named_children if declared else []:
                    identifier = next((c for c in parameter.named_children if c.type == "type_identifier"), None)
                    bound = next((c for c in parameter.named_children if c.type == "type_bound"), None)
                    if identifier is not None:
                        variables[text(identifier)] = qualify(text(bound.named_children[0]), variables, context_of(node)) if bound and bound.named_children else "java.lang.Object"
            return variables

        for n in walk(tree.root_node):
            if n.type in TYPE_DECLARATIONS:
                names = enclosing_types(n) + [text(n.child_by_field_name("name"))]
                scope = tuple(names)
                dotted = ".".join(filter(None, [package] + names))
                binary = ((package + ".") if package else "") + "$".join(names)
                body = n.child_by_field_name("body")
                fields = []
                for member in body.named_children if body is not None else []:
                    if member.type not in ("field_declaration", "constant_declaration"):
                        continue
                    modifiers = next((c for c in member.children if c.type == "modifiers"), None)
                    declared_type = qualify(text(member.child_by_field_name("type")), type_variables(n), scope)
                    for variable in member.named_children:
                        if variable.type == "variable_declarator":
                            fields.append({"name": text(variable.child_by_field_name("name")), "type": declared_type,
                                           "modifiers": text(modifiers).split() if modifiers is not None else [],
                                           "declaration": " ".join(text(member).split()), "line": member.start_point.row + 1})
                superclass, interfaces = None, []
                for child in n.named_children:
                    if child.type == "superclass" and child.named_children:
                        superclass = qualify(text(child.named_children[-1]), None, scope[:-1])
                    if child.type in ("super_interfaces", "extends_interfaces"):
                        for type_list in child.named_children:
                            interfaces.extend(qualify(text(t), None, scope[:-1]) for t in type_list.named_children)
                header = data[n.start_byte:body.start_byte if body is not None else n.end_byte].decode(errors="replace")
                self.types[dotted] = TypeInfo(dotted, binary, n.type.removesuffix("_declaration"), str(path), n.start_point.row + 1,
                                              " ".join(header.split()), javadoc_before(n), fields, superclass, interfaces)
                continue
            if n.type == "static_initializer":
                # `static { ... }` runs as <clinit>; index it so analysis
                # results and source lines inside it map to a method.
                names = enclosing_types(n)
                owner = ".".join(filter(None, [package] + names))
                binary_owner = ((package + ".") if package else "") + "$".join(names)
                signature = owner + ".<clinit>()"
                existing = self.methods.get(signature)
                if existing is None:
                    method = Method(signature, binary_owner + ".<clinit>()V", "<clinit>", owner, binary_owner, str(path), n.start_point.row + 1,
                                    n.end_point.row + 1, {}, "void", ["static"], text(n), "", n, data)
                    method.ranges = [(method.start, method.end)]
                    self.methods[signature] = method
                    self.by_bytecode[method.bytecode_signature] = method
                else:
                    # All static blocks of a class compile into one <clinit>.
                    existing.ranges.append((n.start_point.row + 1, n.end_point.row + 1))
                    existing.source += "\n" + text(n)
                    existing.end = max(existing.end, n.end_point.row + 1)
                continue
            if n.type not in ("method_declaration", "constructor_declaration"):
                continue
            names = enclosing_types(n)
            owner = ".".join(filter(None, [package] + names))
            binary_owner = ((package + ".") if package else "") + "$".join(names)
            constructor = n.type == "constructor_declaration"
            name = "<init>" if constructor else text(n.child_by_field_name("name"))
            variables = type_variables(n)
            scope = tuple(names)
            ret = "void" if constructor else qualify(text(n.child_by_field_name("type")) + text(n.child_by_field_name("dimensions")), variables, scope)
            params = {}
            parameters = n.child_by_field_name("parameters")
            for p in parameters.named_children if parameters else []:
                if p.type == "spread_parameter":
                    # tree-sitter exposes varargs as an unnamed type plus a declarator.
                    kind = next(c for c in p.named_children if c.type not in ("modifiers", "variable_declarator"))
                    declarator = next(c for c in p.named_children if c.type == "variable_declarator")
                    params[text(declarator.child_by_field_name("name"))] = qualify(text(kind), variables, scope) + "[]" + text(declarator.child_by_field_name("dimensions"))
                elif p.type == "formal_parameter":
                    # C-style `byte b[]` keeps its dimensions on the declarator.
                    params[text(p.child_by_field_name("name"))] = qualify(text(p.child_by_field_name("type")) + text(p.child_by_field_name("dimensions")), variables, scope)
            modifiers = next((c for c in n.children if c.type == "modifiers"), None)
            signature = owner + "." + name + "(" + ", ".join(params.values()) + ")"
            # Non-static inner class constructors take the outer instance first.
            outer = ""
            if constructor and len(names) > 1:
                declaring = n.parent.parent if n.parent is not None else None
                if declaring is not None and declaring.type == "class_declaration" and "static" not in text(next((c for c in declaring.children if c.type == "modifiers"), None)).split():
                    outer = "L" + (((package + ".") if package else "") + "$".join(names[:-1])).replace(".", "/") + ";"
            bytecode = binary_owner + "." + name + "(" + outer + "".join(descriptor(t) for t in params.values()) + ")" + descriptor(ret)
            method = Method(signature, bytecode, name, owner, binary_owner, str(path), n.start_point.row + 1, n.end_point.row + 1,
                            params, ret, text(modifiers).split() if modifiers is not None else [], text(n), javadoc_before(n), n, data)
            self.methods[signature] = method
            self.by_bytecode[bytecode] = method

    def at(self, file: str, line: int, owner: str | None = None) -> Method | None:
        """Innermost method, constructor or static initializer containing `line`."""
        def contains(m):
            return any(a <= line <= b for a, b in getattr(m, "ranges", [(m.start, m.end)]))
        candidates = [m for m in self.methods.values()
                      if (m.file.endswith("/" + file) or Path(m.file).name == file) and contains(m)
                      and (owner is None or m.binary_owner == owner or m.owner == owner)]
        return min(candidates, key=lambda m: m.end - m.start) if candidates else None

    def lookup(self, owner: str, name: str) -> list[Method]:
        """Methods `name` declared in `owner` or its project superclasses."""
        found, current, seen = [], owner, set()
        while current and current not in seen:
            seen.add(current)
            found.extend(m for m in self.methods.values() if m.owner == current and m.name == name)
            info = self.types.get(current)
            current = info.superclass if info else None
        return found

    def relative(self, file: str) -> str:
        for root in self.roots:
            try:
                return str(Path(file).resolve().relative_to(root))
            except ValueError:
                continue
        return file
