"""Java source locations and test expectations obtained from real AST nodes."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import hashlib
import json
import math
from lark import Tree
from typing import Any

import tree_sitter_java
from tree_sitter import Language, Parser

from .models import Evidence, EvidenceBundle, TestExpectation
from .validation.expressions import parse, evaluate

PARSER = Parser(Language(tree_sitter_java.language()))
JDK_CLASSES = frozenset((Path(__file__).with_name("jdk11-classes.txt")).read_text().split())
PRIMITIVES = {"void": "V", "boolean": "Z", "byte": "B", "char": "C", "short": "S", "int": "I", "long": "J", "float": "F", "double": "D"}


def source_digest(roots):
    files={}
    for i,root in enumerate(roots):
        path=Path(root)
        for file in sorted(path.rglob('*.java')):
            files[str(i)+'/'+str(file.relative_to(path))]=hashlib.sha256(file.read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(files,sort_keys=True).encode()).hexdigest()


def walk(node):
    yield node
    for child in node.named_children:
        yield from walk(child)


def test_value(expression,bindings):
    """Recover only scalar expressions without unmodeled Java overflow/float32."""
    tree=parse(expression)
    def inspect(node):
        if not isinstance(node,Tree):return
        if str(node.data)=='number' and str(node.children[0]).endswith(('f','F')):
            raise ValueError('Java float32 expression requires typed evaluation')
        for child in node.children:inspect(child)
        prefixes=[node]
        if str(node.data) in ('sum','product'):
            prefixes=[Tree(node.data,node.children[:i+1]) for i in range(2,len(node.children),2)]
        for part in prefixes:
            value=evaluate(part,bindings)
            if type(value) is int and not -(2**31)<=value<2**31:
                raise ValueError('Test arithmetic outside the conservatively supported int32 range')
            if type(value) is float and not math.isfinite(value):raise ValueError('Non-finite floating-point test value')
    inspect(tree)
    return evaluate(tree,bindings)


@dataclass
class Method:
    signature: str
    bytecode_signature: str
    name: str
    owner: str
    file: str
    start: int
    end: int
    parameters: dict[str, str]
    return_type: str
    source: str
    javadoc: str
    declaration_byte: int
    node: Any = field(repr=False)
    data: bytes = field(repr=False)


class SourceIndex:
    def __init__(self, roots: list[str]):
        self.methods: dict[str, Method] = {}
        self.parents: dict[str,str] = {}
        # Every direct project supertype (superclass and interfaces), for
        # closed-world override search; `parents` keeps only superclasses.
        self.supertypes: dict[str,list[str]] = {}
        self.interfaces: set[str] = set()
        self.classes: dict[str,Any] = {}
        self.class_data: dict[str,bytes] = {}
        self.field_types: dict[str,dict[str,str]] = {}
        self.errors: list[str] = []
        files = sorted({p.resolve() for root in roots for p in Path(root).rglob("*.java")})
        # Simple names resolve against the real compilation scope: explicit
        # imports, same-package top-level types, on-demand imports, java.lang.
        self.declared: set[str] = set()
        for root in roots:
            for path in Path(root).rglob("*.java"):
                package = '.'.join(path.resolve().relative_to(Path(root).resolve()).parent.parts)
                self.declared.add(((package + '.') if package else '') + path.stem)
        for path in files:
            self._read(path)

    def _read(self, path: Path):
        data = path.read_bytes()
        tree = PARSER.parse(data)
        if tree.root_node.has_error:
            self.errors.append(str(path))
        text = lambda n: data[n.start_byte:n.end_byte].decode(errors="replace") if n else ""
        package = ""
        imports = {}
        wildcards = []
        for n in tree.root_node.named_children:
            if n.type == "package_declaration": package = text(n).removeprefix("package").strip(" ;\n")
            if n.type == "import_declaration":
                name = text(n).removeprefix("import").strip(" ;\n")
                if name.startswith("static "): continue
                if name.endswith(".*"): wildcards.append(name[:-2])
                else: imports[name.rsplit('.', 1)[-1]] = name

        def qualify(t, variables=()):
            t = re.sub(r"<.*>", "", t).replace("...", "[]").strip()
            suffix = "[]" * t.count("[]")
            base = t.replace("[]", "")
            # A type variable erases to its first bound, or Object if unbounded.
            if base in variables: return variables[base] + suffix
            if base in PRIMITIVES or '.' in base: return base + suffix
            if base in imports: return imports[base] + suffix
            local = ((package + ".") if package else "") + base
            if local in self.declared: return local + suffix
            for scope in wildcards:
                if scope + '.' + base in self.declared or scope + '.' + base in JDK_CLASSES: return scope + '.' + base + suffix
            if 'java.lang.' + base in JDK_CLASSES: return 'java.lang.' + base + suffix
            return local + suffix

        def descriptor(t):
            arrays = '[' * t.count("[]")
            base = t.replace("[]", "")
            return arrays + PRIMITIVES.get(base, 'L' + base.replace('.', '/') + ';')

        for n in walk(tree.root_node):
            if n.type=='class_declaration':
                owner=((package+'.') if package else '')+text(n.child_by_field_name('name'))
                self.classes[owner]=n
                self.class_data[owner]=data
                self.field_types[owner]={}
                for declaration in n.child_by_field_name('body').named_children:
                    if declaration.type!='field_declaration':continue
                    for variable in declaration.named_children:
                        if variable.type=='variable_declarator':
                            self.field_types[owner][text(variable.child_by_field_name('name'))]=qualify(text(declaration.child_by_field_name('type')))
                superclass=n.child_by_field_name('superclass')
                if superclass and superclass.named_children:self.parents[owner]=qualify(text(superclass.named_children[-1]))
            if n.type in ('class_declaration','interface_declaration','enum_declaration'):
                names_=[];scope=n
                while scope is not None:
                    if scope.type in ('class_declaration','interface_declaration','enum_declaration'):names_.append(text(scope.child_by_field_name('name')))
                    scope=scope.parent
                declared=((package+'.') if package else '')+'.'.join(reversed(names_))
                if n.type=='interface_declaration':self.interfaces.add(declared)
                supers=[]
                for child in n.named_children:
                    if child.type=='superclass' and child.named_children:supers.append(qualify(text(child.named_children[-1])))
                    if child.type in ('super_interfaces','extends_interfaces'):
                        for type_list in child.named_children:
                            supers.extend(qualify(text(t)) for t in type_list.named_children)
                self.supertypes[declared]=supers
            if n.type != "method_declaration": continue
            names = []
            parent = n.parent
            while parent:
                if parent.type in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration"):
                    names.append(text(parent.child_by_field_name("name")))
                parent = parent.parent
            owner = '.'.join(filter(None, [package] + list(reversed(names))))
            name = text(n.child_by_field_name("name"))
            variables = {}
            scopes = []
            scope = n
            while scope is not None:
                scopes.append(scope);scope = scope.parent
            for scope in reversed(scopes):  # inner declarations shadow outer ones
                declared = scope.child_by_field_name("type_parameters")
                for parameter in declared.named_children if declared else []:
                    identifier = next((c for c in parameter.named_children if c.type == "type_identifier"), None)
                    bound = next((c for c in parameter.named_children if c.type == "type_bound"), None)
                    if identifier:
                        variables[text(identifier)] = qualify(text(bound.named_children[0]), variables) if bound and bound.named_children else "java.lang.Object"
            ret = qualify(text(n.child_by_field_name("type")) + text(n.child_by_field_name("dimensions")), variables)
            params = {}
            parameters = n.child_by_field_name("parameters")
            for p in parameters.named_children if parameters else []:
                if p.type not in ("formal_parameter", "spread_parameter"): continue
                if p.type == "spread_parameter":
                    # tree-sitter exposes varargs as an unnamed type plus a declarator.
                    kind = next(c for c in p.named_children if c.type not in ("modifiers", "variable_declarator"))
                    declarator = next(c for c in p.named_children if c.type == "variable_declarator")
                    params[text(declarator.child_by_field_name("name"))] = qualify(text(kind), variables) + "[]" + text(declarator.child_by_field_name("dimensions"))
                    continue
                # C-style `byte b[]` keeps its dimensions on the declarator.
                params[text(p.child_by_field_name("name"))] = qualify(text(p.child_by_field_name("type")) + text(p.child_by_field_name("dimensions")), variables)
            signature = owner + '.' + name + '(' + ', '.join(params.values()) + ')'
            binary_owner=((package+'.') if package else '')+'$'.join(reversed(names))
            bc = binary_owner + '.' + name + '(' + ''.join(descriptor(t) for t in params.values()) + ')' + descriptor(ret)
            before = data[:n.start_byte].decode(errors="replace")
            doc = re.search(r"(/\*\*(?:(?!\*/)[\s\S])*\*/)\s*$", before)
            self.methods[signature] = Method(signature, bc, name, owner, str(path), n.start_point.row + 1, n.end_point.row + 1, params, ret, text(n), doc.group(1) if doc else "", n.start_byte, n, data)

    def unoverridden(self) -> set[str]:
        """Methods no project subclass, anonymous class or enum constant overrides.

        Closed world over the indexed sources (production and tests): a call
        dispatched on these may only reach the declared body.
        """
        def key(m):return m.name+m.bytecode_signature[m.bytecode_signature.index('('):m.bytecode_signature.index(')')+1]
        children={}
        for child,parent in self.parents.items():children.setdefault(parent,set()).add(child)
        overridden_names=set()
        for data in {m.data for m in self.methods.values()}:
            tree=PARSER.parse(data)
            for node in walk(tree.root_node):
                if node.type in ('class_body','enum_body') and node.parent is not None and node.parent.type in ('object_creation_expression','enum_constant'):
                    for member in node.named_children:
                        if member.type=='method_declaration':
                            name=member.child_by_field_name('name')
                            overridden_names.add(data[name.start_byte:name.end_byte].decode())
        by_owner={}
        for m in self.methods.values():by_owner.setdefault(m.owner,set()).add(key(m))
        result=set()
        for m in self.methods.values():
            # Interface/default methods have untracked implementors.
            if m.owner not in self.classes or m.name in overridden_names:continue
            pending=list(children.get(m.owner,()));seen=set();clash=False
            while pending and not clash:
                child=pending.pop()
                if child in seen:continue
                seen.add(child);clash=key(m) in by_owner.get(child,set())
                pending.extend(children.get(child,()))
            if not clash:result.add(m.signature)
        return result

    def overrides(self) -> dict[str, list[str]]:
        """Erased signature -> owners of every project class redeclaring it.

        None of an overriding anonymous class/enum constant body can be named, so
        such methods are omitted (their dispatch stays unknown).
        """
        def key(m):return m.name+m.bytecode_signature[m.bytecode_signature.index('('):m.bytecode_signature.index(')')+1]
        children={}
        for child,supers in self.supertypes.items():
            for parent in supers:children.setdefault(parent,set()).add(child)
        anonymous=set()
        for data in {m.data for m in self.methods.values()}:
            for node in walk(PARSER.parse(data).root_node):
                if node.type in ('class_body','enum_body') and node.parent is not None and node.parent.type in ('object_creation_expression','enum_constant'):
                    for member in node.named_children:
                        if member.type=='method_declaration':
                            name=member.child_by_field_name('name');anonymous.add(data[name.start_byte:name.end_byte].decode())
        by_owner={}
        for m in self.methods.values():by_owner.setdefault(m.owner,{})[key(m)]=m
        functional={i for i in self.interfaces if sum(1 for m in by_owner.get(i,{}).values() if m.node.child_by_field_name('body') is None and not re.search(r'\b(static|default)\b',m.source.split('(',1)[0]))==1}
        result={}
        for m in self.methods.values():
            if m.owner not in self.classes and m.owner not in self.interfaces or m.name in anonymous:continue
            # Lambdas and method references implement functional interfaces
            # invisibly; an interface with one abstract method stays open.
            if m.owner in functional:continue
            owners=[];pending=list(children.get(m.owner,()));seen=set()
            while pending:
                child=pending.pop()
                if child in seen:continue
                seen.add(child)
                if key(m) in by_owner.get(child,{}):owners.append(child)
                pending.extend(children.get(child,()))
            if owners:result[m.signature]=sorted(owners)
        return result

    def field_readers_for_lines(self, locations) -> set[str]:
        """Methods of the same class that read fields written on initializer lines."""
        result=set()
        for file,line in locations:
            for owner,node in self.classes.items():
                data=self.class_data[owner]
                path=next((m.file for m in self.methods.values() if m.owner==owner),'')
                if not (path.endswith(file) or Path(path).name==file):continue
                if not node.start_point.row+1<=line<=node.end_point.row+1:continue
                written=set()
                for child in walk(node):
                    if child.start_point.row+1>line or child.end_point.row+1<line:continue
                    if child.type=='assignment_expression':
                        left=child.child_by_field_name('left')
                        if left is not None and left.type=='identifier':written.add(data[left.start_byte:left.end_byte].decode())
                    if child.type=='method_invocation':
                        receiver=child.child_by_field_name('object')
                        if receiver is not None and receiver.type=='identifier':written.add(data[receiver.start_byte:receiver.end_byte].decode())
                    if child.type=='variable_declarator' and child.parent is not None and child.parent.type=='field_declaration':
                        name=child.child_by_field_name('name');written.add(data[name.start_byte:name.end_byte].decode())
                written&=set(self.field_types.get(owner,{}))
                for m in self.methods.values():
                    if m.owner!=owner or not written:continue
                    if any(n.type=='identifier' and m.data[n.start_byte:n.end_byte].decode() in written for n in walk(m.node.child_by_field_name('body') or m.node)):
                        result.add(m.signature)
        return result

    def at(self, file: str, line: int, owner: str | None = None) -> Method | None:
        candidates = [m for m in self.methods.values() if (m.file.endswith(file) or Path(m.file).name == file) and m.start <= line <= m.end
                      and (owner is None or m.bytecode_signature.rsplit('.',1)[0] == owner)]
        return min(candidates, key=lambda m: m.end-m.start) if candidates else None

    def bytecode(self, signature: str) -> str:
        return self.methods[signature].bytecode_signature

    def lookup_method(self,owner: str,name: str) -> Method | None:
        seen=set()
        while owner and owner not in seen:
            seen.add(owner)
            matches=[m for m in self.methods.values() if m.owner==owner and m.name==name and not m.parameters]
            if len(matches)==1:return matches[0]
            owner=self.parents.get(owner,'')
        return None

    def resolve_call(self, invocation, data: bytes, owners: dict[str, str]) -> Method | None:
        text = lambda n: data[n.start_byte:n.end_byte].decode() if n else ""
        name = text(invocation.child_by_field_name("name"))
        args = invocation.child_by_field_name("arguments").named_children
        receiver = text(invocation.child_by_field_name("object"))
        owner = owners.get(receiver, receiver)
        object_node=invocation.child_by_field_name('object')
        if object_node and object_node.type=='object_creation_expression':owner=text(object_node.child_by_field_name('type'))
        matches = [m for m in self.methods.values() if m.name == name and len(m.parameters) == len(args) and (not owner or m.owner.endswith(owner))]
        # Ambiguous overloads must not be guessed from argument count.
        return matches[0] if len(matches) == 1 else None


def receiver_prestate(index, method, invocation, test, creations, values):
    """Recover a fresh receiver only from straight-line, scalar constructors.

    An existing field receiver, alias, prior call, escaped object, superclass,
    or constructor with effects outside scalar assignments remains unsupported.
    This never observes the buggy method's result as its intended post-state.
    """
    data=test.data
    text=lambda n:data[n.start_byte:n.end_byte].decode() if n else ''
    receiver=invocation.child_by_field_name('object')
    if receiver is None:raise ValueError('Receiver pre-state is unavailable')
    if receiver.type=='object_creation_expression':creation=receiver
    elif receiver.type=='identifier':
        name=text(receiver);creation=creations.get(name)
        # The declaration and this call must be the only references: no aliases,
        # mutation, escape to another method or earlier receiver calls.
        uses=[n for n in walk(test.node) if n.type=='identifier' and text(n)==name]
        if len(uses)!=2:raise ValueError('Receiver is aliased, escaped or used more than once')
    else:raise ValueError('Receiver construction is unavailable')
    if creation is None or creation.type!='object_creation_expression':raise ValueError('Receiver is not freshly constructed')
    if index.parents.get(method.owner) not in (None,'java.lang.Object'):raise ValueError('Superclass state is unsupported')
    klass=index.classes.get(method.owner)
    if klass is None:raise ValueError('Receiver class is unavailable')
    class_data=index.class_data[method.owner]
    ctext=lambda n:class_data[n.start_byte:n.end_byte].decode() if n else ''
    state={}
    body=klass.child_by_field_name('body')
    for declaration in body.named_children:
        if declaration.type=='static_initializer' or declaration.type=='block':raise ValueError('Initializer block state is unsupported')
        if declaration.type!='field_declaration':continue
        if re.search(r'\bstatic\b',ctext(declaration)):continue
        field_type=ctext(declaration.child_by_field_name('type'))
        for variable in declaration.named_children:
            if variable.type!='variable_declarator':continue
            name=ctext(variable.child_by_field_name('name'));initial=variable.child_by_field_name('value')
            if initial is not None:state[name]=test_value(ctext(initial),state)
            elif field_type in ('byte','short','int','long','double'):state[name]=0
            elif field_type=='boolean':state[name]=False
            elif field_type in ('char','float'):raise ValueError('Typed character/float32 receiver state is unsupported')
            else:state[name]=None
    arguments=list(creation.child_by_field_name('arguments').named_children)
    constructors=[n for n in body.named_children if n.type=='constructor_declaration']
    if constructors:
        candidates=[n for n in constructors if len(n.child_by_field_name('parameters').named_children)==len(arguments)]
        if len(candidates)!=1:raise ValueError('Constructor overload is ambiguous')
        constructor=candidates[0]
        parameters=list(constructor.child_by_field_name('parameters').named_children)
        bindings={ctext(p.child_by_field_name('name')):test_value(text(a),values) for p,a in zip(parameters,arguments)}
        for statement in constructor.child_by_field_name('body').named_children:
            if statement.type!='expression_statement' or len(statement.named_children)!=1:raise ValueError('Constructor needs an explicit state summary')
            assignment=statement.named_children[0]
            if assignment.type!='assignment_expression' or ctext(assignment.child_by_field_name('operator'))!='=':raise ValueError('Constructor effects are unsupported')
            left=assignment.child_by_field_name('left');right=assignment.child_by_field_name('right')
            if left.type!='field_access' or ctext(left.child_by_field_name('object'))!='this':raise ValueError('Only explicit receiver assignments are supported')
            field_name=ctext(left.child_by_field_name('field'))
            if field_name not in state:raise ValueError('Constructor writes unmodeled state')
            state[field_name]=test_value(ctext(right),{**state,**bindings,'this':dict(state)})
    elif arguments:raise ValueError('Constructor arguments cannot be resolved')
    return {**state,'this':dict(state)}


def extract_expectations(index: SourceIndex, tests: list[Method], allowed: set[str]) -> tuple[list[TestExpectation], list[Evidence]]:
    expectations, evidence = [], []
    for test in tests:
        data = test.data
        text = lambda n: data[n.start_byte:n.end_byte].decode() if n else ""
        values: dict[str, Any] = {}
        calls, owners, creations = {}, {}, {}
        current=test.owner;seen=set()
        while current and current not in seen:
            seen.add(current)
            for name,typ in index.field_types.get(current,{}).items():owners.setdefault(name,typ)
            current=index.parents.get(current,'')
        mutated=set()
        for node in walk(test.node):
            if node.type=='assignment_expression':
                left=node.child_by_field_name('left')
                if left and left.type=='identifier':mutated.add(text(left))
            elif node.type=='update_expression':
                mutated.update(text(n) for n in node.named_children if n.type=='identifier')
        for node in walk(test.node):
            if node.type == "local_variable_declaration":
                declared_type = text(node.child_by_field_name("type"))
                for var in node.named_children:
                    if var.type != "variable_declarator": continue
                    name = text(var.child_by_field_name("name")); expr = var.child_by_field_name("value")
                    owners[name] = declared_type
                    if name in mutated or declared_type=='float':continue
                    if not expr: continue
                    if expr.type == "method_invocation": calls[name] = expr
                    elif expr.type=='object_creation_expression':creations[name]=expr
                    else:
                        try: values[name] = test_value(text(expr), values)
                        except Exception: pass
            if node.type != "method_invocation": continue
            name = text(node.child_by_field_name("name"))
            if name not in ("assertEquals", "assertTrue", "assertFalse", "assertNull", "assertNotNull", "assertThrows", "assertArrayEquals"): continue
            args = list(node.child_by_field_name("arguments").named_children)
            if not args: continue
            if name=='assertThrows':
                invocations=[n for n in walk(args[-1]) if n.type=='method_invocation']
                actual=invocations[0] if len(invocations)==1 else args[-1]
            elif name in ('assertEquals','assertArrayEquals'):
                # Resolve the actual producing call before deciding whether a JUnit
                # message argument is present; never shift based only on arity.
                candidates=[i for i,a in enumerate(args[1:],1) if a.type=='method_invocation' or text(a) in calls]
                actual=args[candidates[0]] if len(candidates)==1 else args[1]
            else:actual=args[-1]
            actual_call = actual if actual.type == "method_invocation" else calls.get(text(actual))
            evidence_id = f"test:{test.signature}:{node.start_point.row+1}"
            evidence.append(Evidence(evidence_id, "test_assertion", text(node), test.file, node.start_point.row+1))
            if actual_call is None:
                expectations.append(TestExpectation(evidence_id,'',{},evidence_id=evidence_id,status='UNKNOWN',unknown_reason='Assertion value has no directly mapped producing call'))
                continue
            method = index.resolve_call(actual_call, data, owners)
            if method is None:
                expectations.append(TestExpectation(evidence_id,'',{},evidence_id=evidence_id,status='UNKNOWN',unknown_reason='Producing method or overload cannot be uniquely resolved'))
                continue
            if method.signature not in allowed: continue
            criterion={'method':test.bytecode_signature,'line':actual_call.start_point.row+1,'call':method.bytecode_signature,'kind':'assertion_value','evidence_id':evidence_id}
            try:
                modifiers=method.node.child_by_field_name('modifiers')
                # Instance outputs depend on receiver state, which a mere argument
                # list does not establish. Keep the value-origin criterion anyway.
                old_state={} if re.search(r'\bstatic\b',method.source.split('{',1)[0]) else receiver_prestate(index,method,actual_call,test,creations,values)
                arguments = actual_call.child_by_field_name("arguments").named_children
                inputs = {p: test_value(text(a), values) for p,a in zip(method.parameters,arguments)}
                if name in ('assertNotNull','assertArrayEquals'):raise ValueError('Predicate or aggregate assertion needs symbolic state')
                actual_index=next((i for i,a in enumerate(args) if a==actual),0)
                expected = test_value(text(args[actual_index-1]), values) if name == "assertEquals" else {"assertTrue": True, "assertFalse": False, "assertNull": None}.get(name)
                exception=None
                if name=='assertThrows':
                    exception=text(args[0]).removesuffix('.class')
                    if '.' not in exception:exception='java.lang.'+exception if exception in ('IllegalArgumentException','NullPointerException','RuntimeException','Exception') else test.owner.rsplit('.',1)[0]+'.'+exception
                tolerance = 0.0
                if name == "assertEquals" and len(args)>actual_index+1:
                    tolerance = float(test_value(text(args[actual_index+1]), values))
                expectations.append(TestExpectation(evidence_id,method.signature,inputs,expected,expected_exception=exception,old_state=old_state,tolerance=tolerance,evidence_id=evidence_id,criterion=criterion))
            except Exception as exc:
                expectations.append(TestExpectation(evidence_id,method.signature,{},evidence_id=evidence_id,status="UNKNOWN",criterion=criterion,unknown_reason=str(exc)))
        annotation=re.search(r'@(?:org\.junit\.)?Test\s*\(\s*expected\s*=\s*([\w.]+)\.class\s*\)',test.source)
        if annotation:
            candidates=[]
            for n in walk(test.node):
                if n.type=='method_invocation':
                    m=index.resolve_call(n,data,owners)
                    if m and m.signature in allowed:candidates.append((n,m))
            eid='test-exception:'+test.signature
            evidence.append(Evidence(eid,'test_exception',annotation.group(),test.file,test.start))
            if len(candidates)==1:
                n,m=candidates[0]
                try:
                    old_state={} if re.search(r'\bstatic\b',m.source.split('{',1)[0]) else receiver_prestate(index,m,n,test,creations,values)
                    inputs={p:test_value(text(a),values) for p,a in zip(m.parameters,n.child_by_field_name('arguments').named_children)}
                    exception=annotation.group(1)
                    if '.' not in exception:exception='java.lang.'+exception if exception in ('IllegalArgumentException','NullPointerException','RuntimeException','Exception') else test.owner.rsplit('.',1)[0]+'.'+exception
                    expectations.append(TestExpectation(eid,m.signature,inputs,expected_exception=exception,old_state=old_state,evidence_id=eid))
                except Exception as exc:expectations.append(TestExpectation(eid,m.signature,{},evidence_id=eid,status='UNKNOWN',unknown_reason=str(exc)))
            else:expectations.append(TestExpectation(eid,'',{},evidence_id=eid,status='UNKNOWN',unknown_reason='Expected exception cannot be attributed to one target call'))
    return expectations, evidence


def build_evidence(bug_id: str, workspace: str, roots: list[str], methods: list[str], test_methods: list[str], stacktrace: str = "", classpath: list[str] | None = None) -> EvidenceBundle:
    index = SourceIndex(roots)
    evidence = []
    for signature in methods:
        method = index.methods[signature]
        evidence.append(Evidence('code:' + signature, 'source', method.source, method.file, method.start))
        if method.javadoc: evidence.append(Evidence('doc:' + signature, 'javadoc', method.javadoc, method.file, method.start))
    tests = [index.methods[s] for s in test_methods]
    expectations, assertions = extract_expectations(index,tests,set(methods))
    origins,_=extract_expectations(index,tests,set(index.methods))
    criteria=[t.criterion for t in origins if t.criterion]
    for test in tests:
        for node in walk(test.node):
            if node.type!='method_invocation':continue
            name=node.child_by_field_name('name')
            name=test.data[name.start_byte:name.end_byte].decode() if name else ''
            if name not in ('assertEquals','assertArrayEquals','assertTrue','assertFalse','assertNull','assertNotNull','assertSame','assertNotSame'):continue
            eid=f'test:{test.signature}:{node.start_point.row+1}'
            if any(c['evidence_id']==eid for c in criteria):continue
            # The bytecode bridge binds the actual argument from the exact JUnit
            # overload, even when its producer is a cast, helper or chained call.
            # This does not imply that the expected answer/state is recoverable.
            criteria.append({'method':test.bytecode_signature,'line':node.start_point.row+1,'assertion':name,'kind':'assertion_argument','evidence_id':eid})
    evidence.extend(assertions)
    for m in tests: evidence.append(Evidence('test-source:' + m.signature,'test_source',m.source,m.file,m.start))
    # Stack traces can reach inherited helpers absent from the trigger's body.
    # Keep their source and exact failing assertion as grounded evidence too.
    seen={e.id for e in evidence}
    for owner,name,file,line in re.findall(r'\bat\s+([\w.$]+)\.([\w$<>]+)\(([^:()]+):(\d+)\)',stacktrace):
        method=index.at(file,int(line),owner)
        if method is None:continue
        eid='failure-source:'+method.signature
        if eid not in seen:
            evidence.append(Evidence(eid,'failure_source',method.source,method.file,method.start));seen.add(eid)
        for node in walk(method.node):
            if node.type!='method_invocation' or not node.start_point.row+1<=int(line)<=node.end_point.row+1:continue
            identifier=node.child_by_field_name('name')
            called=method.data[identifier.start_byte:identifier.end_byte].decode() if identifier else ''
            if called not in ('assertEquals','assertArrayEquals','assertTrue','assertFalse','assertNull','assertNotNull','assertSame','assertNotSame','fail'):continue
            eid=f'test:{method.signature}:{line}'
            if eid not in seen:
                evidence.append(Evidence(eid,'test_assertion',method.data[node.start_byte:node.end_byte].decode(),method.file,int(line)));seen.add(eid)
    if stacktrace: evidence.append(Evidence('failure:' + bug_id,'stacktrace',stacktrace))
    return EvidenceBundle(bug_id,str(Path(workspace).resolve()),roots,methods,evidence,expectations,classpath or [],entrypoints=[m.bytecode_signature for m in tests],stacktrace=stacktrace,metadata={"source_parse_errors": index.errors,'assertion_criteria':criteria,'source_digest':source_digest(roots)})
