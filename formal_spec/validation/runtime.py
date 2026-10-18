"""Runtime contract check: run the project's own tests against inline contracts.

Each target method in a throw-away copy of the buggy checkout (never the
original) is renamed to a private ``__brief_orig_<name>`` and replaced by a
wrapper with the original header. The wrapper evaluates every behavior's
preconditions and ``\\old`` captures on entry, calls the original body, then
checks the applicable postconditions, signals clauses and outcome kind. Checks
only log; they never change program behavior. The project's own build compiles
the copy and its tests run. Events are attributed to the test whose frame is
outermost on the stack. Generated code uses Java 6 syntax (the Defects4J
projects compile at source level 1.6).

Verdicts, conservatively:
  * A postcondition, signals or outcome violation in a test that PASSES on the
    buggy code contradicts behavior that test accepts: FAIL.
  * A contract expression that throws when evaluated (JML undefinedness): FAIL.
  * The buggy code must violate the contract in at least one failing trigger
    test; otherwise the contract does not capture the defect: FAIL (explained
    as "excludes the failure" when no behavior applied to trigger calls). If no
    trigger test reached a target method's exit, this is UNKNOWN.
  * Instrumentation that changes which tests fail invalidates the run: UNKNOWN.
Java integer overflow and floating semantics apply at runtime (OpenJML's static
check uses mathematical integers); quantifiers are checked only over bounded
int/long ranges of the form ``lo <= v && v < hi`` (or ``<=``).
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import uuid

from lark import Tree, Token

from ..models import Check, Status
from .expressions import parse

LOG = '__BRIEF_CONTRACT__Log'
PRIMITIVE_DEFAULTS = {'boolean': 'false', 'byte': '(byte) 0', 'short': '(short) 0', 'char': "'\\0'", 'int': '0',
                      'long': '0L', 'float': '0f', 'double': '0d'}

LOG_CLASS = r'''
static final class __BRIEF_CONTRACT__Log {
  private static final ThreadLocal<int[]> DEPTH = new ThreadLocal<int[]>() { protected int[] initialValue() { return new int[1]; } };
  private static final java.util.Set<String> SEEN = new java.util.HashSet<String>();
  private static java.util.Set<String> tests;
  private static java.util.Set<String> names;
  static boolean busy() { return DEPTH.get()[0] > 0; }
  static void begin() { DEPTH.get()[0]++; }
  static void end() { DEPTH.get()[0]--; }
  static final class Undefined extends RuntimeException { Undefined() { super("quantifier evaluation failed"); } }
  static boolean q(Boolean value) { if (value == null) throw new Undefined(); return value.booleanValue(); }
  static boolean nne(Object[] array) { if (array == null) return false; for (int i = 0; i < array.length; i++) if (array[i] == null) return false; return true; }
  static RuntimeException sneaky(Throwable thrown) { __BRIEF_CONTRACT__Log.<RuntimeException>raise(thrown); return null; }
  @SuppressWarnings("unchecked") private static <T extends Throwable> void raise(Throwable thrown) throws T { throw (T) thrown; }
  static String show(Object value) {
    if (value == null) return "null";
    if (value instanceof Throwable) return value.getClass().getName() + ": " + ((Throwable) value).getMessage();
    if (value instanceof String || value instanceof Number || value instanceof Boolean || value instanceof Character) {
      String text = String.valueOf(value); return text.length() > 200 ? text.substring(0, 200) + "..." : text;
    }
    return value.getClass().getName() + "@" + Integer.toHexString(System.identityHashCode(value));
  }
  private static synchronized void load() {
    if (tests != null) return;
    tests = new java.util.HashSet<String>(); names = new java.util.HashSet<String>();
    String path = System.getenv("BRIEF_CONTRACT_TESTS");
    if (path == null) return;
    java.io.BufferedReader reader = null;
    try {
      reader = new java.io.BufferedReader(new java.io.FileReader(path));
      for (String line = reader.readLine(); line != null; line = reader.readLine()) {
        tests.add(line.trim()); int hash = line.indexOf('#'); if (hash >= 0) names.add(line.substring(hash + 1).trim());
      }
    } catch (java.io.IOException ignored) {
    } finally { if (reader != null) try { reader.close(); } catch (java.io.IOException ignored) {} }
  }
  private static String testIn(StackTraceElement[] stack) {
    for (int i = stack.length - 1; i >= 0; i--) if (tests.contains(stack[i].getClassName() + "#" + stack[i].getMethodName())) return stack[i].getClassName() + "#" + stack[i].getMethodName();
    for (int i = stack.length - 1; i >= 0; i--) if (names.contains(stack[i].getMethodName())) return stack[i].getClassName() + "#" + stack[i].getMethodName();
    return null;
  }
  private static String currentTest() {
    load();
    String own = testIn(Thread.currentThread().getStackTrace());
    if (own != null) return own;
    // Code under test may run on a worker thread (e.g. Closure's compiler
    // thread). Tests run one at a time, so a single test frame on any live
    // thread identifies the test; several distinct ones stay unattributed.
    String found = null;
    for (java.util.Map.Entry<Thread, StackTraceElement[]> entry : Thread.getAllStackTraces().entrySet()) {
      String test = testIn(entry.getValue());
      if (test == null) continue;
      if (found != null && !found.equals(test)) return "?";
      found = test;
    }
    return found == null ? "?" : found;
  }
  private static String clean(String text) { return text == null ? "" : text.replace('\t', ' ').replace('\n', ' ').replace('\r', ' '); }
  static synchronized void event(String kind, String method, String behavior, String clause, String detail) {
    String key = clean(kind) + "\t" + clean(method) + "\t" + clean(behavior) + "\t" + clean(clause) + "\t" + clean(currentTest());
    if (!SEEN.add(key)) return;
    String path = System.getenv("BRIEF_CONTRACT_LOG");
    if (path == null) return;
    java.io.FileWriter writer = null;
    try { writer = new java.io.FileWriter(path, true); writer.write(key + "\t" + clean(detail) + "\n"); }
    catch (java.io.IOException ignored) {
    } finally { if (writer != null) try { writer.close(); } catch (java.io.IOException ignored) {} }
  }
}
'''


class Unsupported(ValueError):
    """A clause cannot be checked at runtime; it is reported, never passed."""


class Generator:
    """Java 6 code for contract expressions with hoisted quantifier loops."""

    def __init__(self, log):
        self.log = log;self.counter = 0;self.olds = []

    def fresh(self, prefix):
        self.counter += 1
        return prefix + str(self.counter)

    def old_index(self, tree, bound):
        if bound and _identifiers(tree.children[0]) & bound:raise Unsupported(r'\old of a quantified variable is not runtime-checkable')
        for i, (other, _) in enumerate(self.olds):
            if other == tree:return i
        self.olds.append((tree, None))
        return len(self.olds) - 1

    def gen(self, tree, bound=frozenset()):
        """Return (statements, expression)."""
        from .checker import java_type
        if isinstance(tree, Token):return [], str(tree)
        tag = str(tree.data);c = tree.children
        if tag == 'result':return [], '__brief_result'
        if tag in ('number', 'string', 'identifier', 'char'):return [], str(c[0])
        if tag in ('true', 'false', 'null', 'this'):return [], tag
        if tag == 'old':return [], '__brief_old' + str(self.old_index(tree, bound))
        if tag in ('signed', 'negation', 'complement'):
            s, e = self.gen(c[1], bound);return s, '(' + str(c[0]) + e + ')'
        if tag == 'ternary':
            parts = [self.gen(x, bound) for x in c]
            return [x for p in parts for x in p[0]], '((' + parts[0][1] + ') ? (' + parts[1][1] + ') : (' + parts[2][1] + '))'
        if tag == 'equivalence':
            a, b = self.gen(c[0], bound), self.gen(c[2], bound)
            return a[0] + b[0], '((' + a[1] + ') == (' + b[1] + '))'
        if tag == 'cast':
            s, e = self.gen(c[1], bound);return s, '((' + java_type(c[0]) + ') ' + e + ')'
        if tag == 'instanceof':
            s, e = self.gen(c[0], bound);return s, '(' + e + ' instanceof ' + java_type(c[1]) + ')'
        if tag == 'nonnullelements':
            s, e = self.gen(c[0], bound);return s, self.log + '.nne(' + e + ')'
        if tag == 'implication' and len(c) == 3:
            a, b = self.gen(c[0], bound), self.gen(c[2], bound)
            return a[0] + b[0], '(!(' + a[1] + ') || (' + b[1] + '))'
        if tag == 'quantified':return self.quantifier(tree, bound)
        if tag == 'postfix':
            statements, result = self.gen(c[0], bound)
            for part in c[1:]:
                if part.data == 'member':result += '.' + str(part.children[0])
                elif part.data == 'index':
                    s, e = self.gen(part.children[0], bound);statements += s;result += '[' + e + ']'
                elif part.data == 'call':
                    arguments = part.children[0] if part.children and part.children[0] is not None else None
                    rendered = []
                    for argument in arguments.children if arguments else []:
                        s, e = self.gen(argument, bound);statements += s;rendered.append(e)
                    result += '(' + ', '.join(rendered) + ')'
            return statements, result
        statements, parts = [], []
        for child in c:
            if isinstance(child, Token):parts.append(str(child))
            else:
                s, e = self.gen(child, bound);statements += s;parts.append(e)
        return statements, '(' + ' '.join(parts) + ')'

    def quantifier(self, tree, bound):
        from .checker import java_type
        quantifier, kind, name, domain, body = tree.children
        kind = java_type(kind);name = str(name)
        if kind not in ('int', 'long'):raise Unsupported('Only int/long quantifiers are runtime-checkable')
        bounds = _bounds(domain, name)
        if bounds is None:raise Unsupported('Quantifier range must be written lo <= v && v < hi (or v <= hi)')
        low, high, inclusive = bounds
        forall = str(quantifier) == '\\forall'
        ls, le = self.gen(low, bound);hs, he = self.gen(high, bound)
        bs, be = self.gen(body, bound | {name})
        value = self.fresh('__brief_q');accumulator = self.fresh('__brief_acc')
        loop = ('Boolean ' + value + ' = null; try { boolean ' + accumulator + ' = ' + ('true' if forall else 'false') + '; '
                + 'for (' + kind + ' ' + name + ' = ' + le + '; ' + name + (' <= ' if inclusive else ' < ') + he + '; ' + name + '++) { '
                + ' '.join(bs) + ' if (' + ('!' if forall else '') + '(' + be + ')) { ' + accumulator + ' = ' + ('false' if forall else 'true') + '; break; } } '
                + value + ' = Boolean.valueOf(' + accumulator + '); } catch (Throwable __brief_ignored) { }')
        return ls + hs + [loop], self.log + '.q(' + value + ')'


def _identifiers(tree):
    # Calls without arguments have a None child in the parse tree.
    if tree is None or isinstance(tree, Token):return set()
    if str(tree.data) == 'identifier':return {str(tree.children[0])}
    return set().union(*[_identifiers(c) for c in tree.children]) if tree.children else set()


def _bounds(domain, name):
    """Recognize `lo <= v && v < hi` and `lo <= v && v <= hi`."""
    if not isinstance(domain, Tree) or str(domain.data) != 'conjunction' or len(domain.children) != 3:return None
    def relation(t):
        if isinstance(t, Tree) and str(t.data) == 'relation' and len(t.children) == 3:return t.children[0], str(t.children[1]), t.children[2]
    left, right = relation(domain.children[0]), relation(domain.children[2])
    def variable(t):return isinstance(t, Tree) and str(t.data) == 'identifier' and str(t.children[0]) == name
    if left and right and left[1] == '<=' and variable(left[2]) and variable(right[0]) and right[1] in ('<', '<='):
        return left[0], right[2], right[1] == '<='
    return None


def _quote(text):
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _text(data, node):
    return data[node.start_byte:node.end_byte].decode() if node is not None else ''


def wrapper(method, behaviors, top_level, old_types):
    """Instrumented wrapper plus renamed original, replacing the method text.

    `old_types(expressions)` returns Java types for \\old captures (None when a
    type cannot be resolved, which makes the clauses using it Unsupported).
    Returns (replacement_text, unsupported: {clause_id: reason}).
    """
    from .checker import java_expression
    node, data = method.node, method.data
    body = node.child_by_field_name('body')
    if body is None:raise Unsupported('Target method has no body')
    log = top_level + '.' + LOG
    name = method.name;original = '__brief_orig_' + name
    modifiers = next((child for child in node.children if child.type == 'modifiers'), None)
    static = bool(modifiers) and 'static' in _text(data, modifiers).split()
    returns = _text(data, node.child_by_field_name('type')) + _text(data, node.child_by_field_name('dimensions'))
    void = returns == 'void'
    arguments = ', '.join(method.parameters)
    call = original + '(' + arguments + ')'
    signature = _quote(method.signature)
    generator = Generator(log)
    unsupported = {}
    behavior_code = []
    for index, behavior in enumerate(behaviors):
        guard_statements, guards = [], []
        for clause in behavior.clauses:
            if clause.kind != 'requires':continue
            try:
                s, e = generator.gen(parse(clause.expression));guard_statements += s;guards.append(e)
            except Unsupported as exc:unsupported[clause.id] = str(exc)
        if any(c.id in unsupported for c in behavior.clauses if c.kind == 'requires'):
            # Applicability unknown: check none of this behavior's clauses.
            for clause in behavior.clauses:unsupported.setdefault(clause.id, 'Behavior precondition is not runtime-checkable')
            behavior_code.append(None);continue
        posts = []
        for clause in behavior.clauses:
            if clause.kind not in ('ensures', 'signals'):continue
            try:
                start = len(generator.olds)
                s, e = generator.gen(parse(clause.expression))
                posts.append((clause, s, e, set(range(len(generator.olds)))))
            except Unsupported as exc:unsupported[clause.id] = str(exc)
        behavior_code.append((behavior, guard_statements, ' && '.join('(' + g + ')' for g in guards) or 'true', posts))
    types = old_types([java_expression(tree.children[0]) for tree, _ in generator.olds]) if generator.olds else []
    lines = ['{', 'if (' + log + '.busy()) { ' + ('' if void else 'return ') + call + ';' + (' return;' if void else '') + ' }', log + '.begin();']
    for i, ((tree, _), kind) in enumerate(zip(generator.olds, types)):
        if kind is None:continue
        default = PRIMITIVE_DEFAULTS.get(kind, 'null')
        lines.append(kind + ' __brief_old' + str(i) + ' = ' + default + '; boolean __brief_oldok' + str(i) + ' = false;')
        lines.append('try { __brief_old' + str(i) + ' = ' + java_expression(tree.children[0]) + '; __brief_oldok' + str(i) + ' = true; } catch (Throwable __brief_ignored) { }')
    missing = {i for i, kind in enumerate(types) if kind is None}
    applies = []
    for i, code in enumerate(behavior_code):
        if code is None:continue
        behavior, statements, guard, _ = code
        flag = '__brief_pre' + str(i);applies.append(flag)
        lines.append('boolean ' + flag + ' = false;')
        lines.append('try { ' + ' '.join(statements) + ' ' + flag + ' = ' + guard + '; } catch (Throwable __brief_t) { '
                     + log + '.event("PRECONDITION_ERROR", ' + signature + ', ' + _quote(behavior.id) + ', "", ' + log + '.show(__brief_t)); }')
    lines.append(log + '.end();')
    lines.append(log + '.event("ENTER", ' + signature + ', "", "", "");')
    if applies:
        lines.append('if (!(' + ' || '.join(applies) + ')) ' + log + '.event("NO_BEHAVIOR", ' + signature + ', "", "", "");')
    if not void:lines.append(returns + ' __brief_result;')
    lines.append('try { ' + ('' if void else '__brief_result = ') + call + '; }')
    lines.append('catch (Throwable __brief_thrown) {')
    lines.append(log + '.begin(); try {')
    lines.append('if (!(__brief_thrown instanceof Error)) {')
    for i, code in enumerate(behavior_code):
        if code is None:continue
        behavior, _, _, posts = code
        lines.append('if (__brief_pre' + str(i) + ') {')
        if behavior.kind == 'normal_behavior':
            lines.append(log + '.event("VIOLATION", ' + signature + ', ' + _quote(behavior.id) + ', "<normal_behavior>", "threw " + ' + log + '.show(__brief_thrown));')
        else:
            allowed = list(dict.fromkeys(c.exception_type for c in behavior.clauses if c.kind == 'signals'))
            lines.append('if (!(' + ' || '.join('__brief_thrown instanceof ' + t for t in allowed) + ')) ' + log + '.event("VIOLATION", '
                         + signature + ', ' + _quote(behavior.id) + ', "<signals_only>", "threw " + ' + log + '.show(__brief_thrown));')
            for clause, statements, expression, olds in posts:
                if clause.kind != 'signals':continue
                lines.append('if (__brief_thrown instanceof ' + clause.exception_type + ') { ' + clause.exception_type + ' e = (' + clause.exception_type + ') __brief_thrown; '
                             + _evaluate(log, signature, behavior, clause, statements, expression, olds, missing, '"threw " + ' + log + '.show(__brief_thrown)') + ' }')
        lines.append('}')
    lines.append('}')
    lines.append(log + '.event("EXIT", ' + signature + ', "", "", "exception");')
    lines.append('} finally { ' + log + '.end(); }')
    lines.append('throw ' + log + '.sneaky(__brief_thrown);')
    lines.append('}')
    lines.append(log + '.begin(); try {')
    outcome = '"returned"' if void else '"returned " + ' + log + '.show(__brief_result)'
    for i, code in enumerate(behavior_code):
        if code is None:continue
        behavior, _, _, posts = code
        lines.append('if (__brief_pre' + str(i) + ') {')
        if behavior.kind == 'exceptional_behavior':
            lines.append(log + '.event("VIOLATION", ' + signature + ', ' + _quote(behavior.id) + ', "<exceptional_behavior>", ' + outcome + ');')
        for clause, statements, expression, olds in posts:
            if clause.kind == 'ensures':lines.append(_evaluate(log, signature, behavior, clause, statements, expression, olds, missing, outcome))
        lines.append('}')
    lines.append(log + '.event("EXIT", ' + signature + ', "", "", "normal");')
    lines.append('} finally { ' + log + '.end(); }')
    if not void:lines.append('return __brief_result;')
    lines.append('}')
    header = data[node.start_byte:body.start_byte].decode()
    renamed = _renamed(method, original)
    return header + '\n'.join(lines) + '\n' + renamed, unsupported


def _evaluate(log, signature, behavior, clause, statements, expression, olds, missing, outcome):
    unavailable = [i for i in sorted(olds) if i not in missing]
    if any(i in missing for i in olds):
        return log + '.event("UNCHECKED", ' + signature + ', ' + _quote(behavior.id) + ', ' + _quote(clause.id) + ', "old value type unresolved");'
    ready = ' && '.join('__brief_oldok' + str(i) for i in unavailable)
    check = ('try { ' + ' '.join(statements) + ' if (!(' + expression + ')) ' + log + '.event("VIOLATION", ' + signature + ', ' + _quote(behavior.id) + ', '
             + _quote(clause.id) + ', ' + outcome + '); } catch (Throwable __brief_t) { ' + log + '.event("EVALUATION_ERROR", ' + signature + ', '
             + _quote(behavior.id) + ', ' + _quote(clause.id) + ', ' + log + '.show(__brief_t)); }')
    if not ready:return check
    return 'if (!(' + ready + ')) ' + log + '.event("UNCHECKED", ' + signature + ', ' + _quote(behavior.id) + ', ' + _quote(clause.id) + ', "old value unavailable"); else { ' + check + ' }'


def _renamed(method, original):
    """The original method as a private renamed copy (no overriding annotations)."""
    node, data = method.node, method.data
    pieces = []
    for child in node.children:
        text = _text(data, child)
        if child.type == 'modifiers':
            words = []
            for part in child.children:
                part_text = _text(data, part)
                if part.type in ('marker_annotation', 'annotation'):
                    if 'SuppressWarnings' in part_text:words.append(part_text)
                    continue
                if part_text in ('public', 'protected', 'private'):continue
                words.append(part_text)
            text = ' '.join(['private'] + words)
        elif child == node.child_by_field_name('name'):text = original
        pieces.append(text)
    if not any(child.type == 'modifiers' for child in node.children):pieces.insert(0, 'private')
    return ' '.join(pieces)


def instrument(spec, index, sources, top_level_of, old_types):
    """New source text per file and unsupported clause reasons."""
    by_file = {}
    for behavior in spec.behaviors:
        method = index.methods[behavior.method]
        by_file.setdefault(method.file, {}).setdefault(method.signature, (method, []))[1].append(behavior)
    texts, unsupported = {}, {}
    for file, methods in by_file.items():
        data = Path(file).read_bytes()
        edits = []
        tops = set()
        for method, behaviors in methods.values():
            top = top_level_of(method)
            tops.add(top)
            replacement, skipped = wrapper(method, behaviors, top, lambda expressions, m=method: old_types(m, expressions))
            unsupported.update(skipped)
            edits.append((method.node.start_byte, method.node.end_byte, replacement.encode()))
        for top in tops:
            node = index.classes.get(top)
            if node is None:raise Unsupported('Top-level class source unavailable: ' + top)
            body = node.child_by_field_name('body')
            edits.append((body.end_byte - 1, body.end_byte - 1, LOG_CLASS.encode()))
        for start, end, text in sorted(edits, reverse=True):data = data[:start] + text + data[end:]
        texts[file] = data.decode()
    return texts, unsupported


def parse_log(path):
    events = []
    if not path.exists():return events
    for line in path.read_text(errors='replace').splitlines():
        fields = line.split('\t')
        if len(fields) >= 6:events.append(dict(zip(('kind', 'method', 'behavior', 'clause', 'test', 'detail'), fields[:5] + ['\t'.join(fields[5:])])))
    return events


def test_candidates(frame, executed, index):
    """Executed `Class::method` tests a logged `Class#method` frame can belong to.

    A frame names the declaring class; an inherited test method runs once per
    subclass, so several executed tests can match.
    """
    owner, _, name = frame.partition('#')
    if owner + '::' + name in executed:return [owner + '::' + name]
    candidates = []
    for test in executed:
        cls, _, method = test.partition('::')
        if method != name:continue
        current = cls;seen = set()
        while current and current not in seen:
            if current == owner.replace('$', '.'):candidates.append(test);break
            seen.add(current);current = index.parents.get(current, '')
    return sorted(candidates)


def test_identity(frame, executed, index):
    """Map a logged `Class#method` frame to an executed `Class::method` test."""
    owner, _, name = frame.partition('#')
    if owner + '::' + name in executed:return owner + '::' + name
    candidates = []
    for test in executed:
        cls, _, method = test.partition('::')
        if method != name:continue
        current = cls;seen = set()
        while current and current not in seen:
            if current == owner.replace('$', '.'):candidates.append(test);break
            seen.add(current);current = index.parents.get(current, '')
    return candidates[0] if len(candidates) == 1 else None


def verdicts(spec, events, failing, executed, triggers, index, unsupported):
    """Checks from runtime events. Test sets use `Class::method` identities."""
    checks = []
    clauses = {c.id: (b, c) for b in spec.behaviors for c in b.clauses}
    by_clause = {}
    unattributed = []
    detected = [];entered_triggers = set();exited_triggers = set()
    excluded = [];unchecked = {}
    for event in events:
        test = test_identity(event['test'], executed, index) if event['test'] != '?' else None
        # An unattributed NO_BEHAVIOR (e.g. a call from a fixture's setUp) is no
        # evidence either way; unattributed violations/errors are unknowns.
        if test is None and event['kind'] in ('VIOLATION', 'EVALUATION_ERROR', 'PRECONDITION_ERROR'):
            unattributed.append(event);continue
        if test is None and event['kind'] == 'NO_BEHAVIOR':continue
        is_trigger = test in triggers
        if event['kind'] == 'ENTER' and is_trigger:entered_triggers.add(test)
        if event['kind'] == 'EXIT' and is_trigger:exited_triggers.add(test)
        if event['kind'] == 'VIOLATION':
            if test in failing:
                if is_trigger:detected.append(event)
                continue
            target = event['clause'] if event['clause'] in clauses else event['behavior']
            by_clause.setdefault(target, []).append('violated in passing test ' + test + ' (' + event['detail'] + ')')
        elif event['kind'] in ('EVALUATION_ERROR', 'PRECONDITION_ERROR'):
            target = event['clause'] or event['behavior']
            by_clause.setdefault(target, []).append('expression raised ' + event['detail'] + ' in test ' + test + '; guard it so it is defined whenever evaluated')
        elif event['kind'] == 'NO_BEHAVIOR' and is_trigger:
            excluded.append(test)
        elif event['kind'] == 'UNCHECKED':
            target = event['clause'] or event['behavior']
            if 'type unresolved' in event['detail']:unchecked.setdefault(target, event['detail'])
            else:by_clause.setdefault(target, []).append('the \\old value could not be evaluated on entry although the behavior applies (test ' + str(test) + '); \\old operands must be defined whenever the precondition holds')
    for clause_id, (behavior, clause) in clauses.items():
        if clause.kind == 'assignable':continue
        problems = by_clause.get(clause.id, []) + by_clause.get(behavior.id, [])
        if problems:
            checks.append(Check(clause.id, 'runtime_check', Status.FAIL, '; '.join(sorted(set(problems))[:5])))
        elif clause.id in unsupported or clause.id in unchecked:
            checks.append(Check(clause.id, 'runtime_check', Status.UNKNOWN, unsupported.get(clause.id) or unchecked[clause.id]))
        else:
            checks.append(Check(clause.id, 'runtime_check', Status.PASS))
    if unattributed:
        checks.append(Check('bundle', 'runtime_attribution', Status.UNKNOWN, str(len(unattributed)) + ' contract event(s) could not be attributed to a test: ' + '; '.join(e['kind'] + ' ' + e['clause'] + ' ' + e['detail'] for e in unattributed[:3])))
    if detected:
        checks.append(Check('bundle', 'runtime_bug_detection', Status.PASS, 'Buggy code violates ' + ', '.join(sorted({e['clause'] or e['behavior'] for e in detected})) + ' in failing trigger test(s) ' + ', '.join(sorted({test_identity(e['test'], executed, index) for e in detected}))))
    elif excluded:
        # A failing trigger may also make calls the contract need not describe;
        # this matters only when no call in any trigger violates the contract.
        checks.append(Check('bundle', 'runtime_bug_detection', Status.FAIL, 'No behavior precondition holds for target calls in failing trigger test(s) ' + ', '.join(sorted(set(excluded))) + ' and no clause is violated there; the contract excludes the failure that must be repaired'))
    elif exited_triggers:
        checks.append(Check('bundle', 'runtime_bug_detection', Status.FAIL, 'The buggy code satisfies every contract clause in failing trigger test(s) ' + ', '.join(sorted(exited_triggers)) + '; the contract does not capture the defect'))
    else:
        reason = 'reached but never returned or threw' if entered_triggers else 'never reached'
        checks.append(Check('bundle', 'runtime_bug_detection', Status.UNKNOWN, 'Target methods were ' + reason + ' in failing trigger tests'))
    return checks


def runtime_check(spec, bundle, index, runner, output: Path, old_types) -> list[Check]:
    """Instrument, build and test a copy of `bundle.workspace` with `runner`."""
    # Tests run with the copy as working directory; every path must be absolute.
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    try:
        baseline = runner.baseline(output)
    except Exception as exc:
        return [Check('bundle', 'runtime_check', Status.UNKNOWN, 'Baseline test run failed: ' + str(exc)[-1500:])]
    workspace = Path(bundle.workspace).resolve()
    def top_level_of(method):
        owner = method.owner
        while '.' in owner and owner.rsplit('.', 1)[0] in index.classes:owner = owner.rsplit('.', 1)[0]
        return owner
    try:
        texts, unsupported = instrument(spec, index, bundle.source_roots, top_level_of, old_types)
    except Unsupported as exc:
        return [Check('bundle', 'runtime_check', Status.UNKNOWN, str(exc))]
    copy = output / ('copy-' + uuid.uuid4().hex[:12])
    try:
        runner.copy(copy)
        for file, text in texts.items():
            relative = Path(file).resolve().relative_to(workspace)
            (copy / relative).write_text(text)
            (output / ('instrumented-' + Path(file).name)).write_text(text)
        compiled = runner.compile(copy)
        if not compiled[0]:
            return [Check('bundle', 'runtime_check', Status.UNKNOWN, 'Instrumented copy did not compile (rename variables that clash with method locals, or simplify the expression): ' + compiled[1][-2500:])]
        log = output / 'contract-events.tsv'
        failing, executed = runner.test(copy, {'BRIEF_CONTRACT_LOG': str(log), 'BRIEF_CONTRACT_TESTS': str(baseline['names_file'])})
        if failing != baseline['failing']:
            changed = sorted(failing ^ baseline['failing'])
            return [Check('bundle', 'runtime_check', Status.UNKNOWN, 'Instrumentation changed test outcomes (' + ', '.join(changed[:5]) + '); runtime check invalid')]
        events = parse_log(log)
        triggers = set(bundle.metadata.get('triggers') or [p['trigger'] for p in bundle.metadata.get('per_test', [])] or ([bundle.metadata['trigger']] if bundle.metadata.get('trigger') else []))
        # Inherited test methods make some events ambiguous. Rerun each
        # candidate test alone; its own log attributes events with certainty.
        # Only violations/errors (and trigger-test entries) need a certain test;
        # ENTER/EXIT of passing inherited tests carry no verdict.
        decisive = ('VIOLATION', 'EVALUATION_ERROR', 'PRECONDITION_ERROR', 'NO_BEHAVIOR', 'UNCHECKED')
        ambiguous = set()
        for event in events:
            if event['test'] == '?' or test_identity(event['test'], executed, index) is not None:continue
            candidates = test_candidates(event['test'], executed, index)
            if event['kind'] in decisive or set(candidates) & triggers:ambiguous.update(candidates)
        if ambiguous and len(ambiguous) <= 60 and hasattr(runner, 'test_single'):
            kept = [e for e in events if e['test'] == '?' or test_identity(e['test'], executed, index) is not None]
            for number, test in enumerate(sorted(ambiguous)):
                single = output / ('contract-events-single-' + str(number) + '.tsv')
                runner.test_single(copy, test, {'BRIEF_CONTRACT_LOG': str(single), 'BRIEF_CONTRACT_TESTS': str(baseline['names_file'])})
                for event in parse_log(single):
                    kept.append({**event, 'test': test.replace('::', '#')})
            events = kept
        return verdicts(spec, events, failing, executed, triggers, index, unsupported)
    except Exception as exc:
        return [Check('bundle', 'runtime_check', Status.UNKNOWN, type(exc).__name__ + ': ' + str(exc)[-1500:])]
    finally:
        if copy.exists():shutil.rmtree(copy, ignore_errors=True)


class Defects4JRunner:
    """Copy, compile and test a Defects4J checkout without touching the original."""

    def __init__(self, workspace: Path, relevant_only=True, timeout=1800):
        self.workspace = Path(workspace).resolve();self.relevant_only = relevant_only;self.timeout = timeout
        self._baseline = None

    @staticmethod
    def _tests(path: Path):
        names = set()
        if not path.exists():return names
        for line in path.read_text(errors='replace').splitlines():
            match = re.match(r'\s*([\w$]+)\(([\w.$]+)\)\s*$', line)
            if match:names.add(match.group(2) + '::' + match.group(1))
        return names

    @staticmethod
    def _failing(path: Path):
        return {line[4:].strip() for line in path.read_text(errors='replace').splitlines() if line.startswith('--- ')} if path.exists() else set()

    def copy(self, destination: Path):
        shutil.copytree(self.workspace, destination, symlinks=True, ignore=shutil.ignore_patterns('.git'))

    def compile(self, directory: Path):
        from ..adapters.defects4j import command
        proc = command(['compile'], directory, self.timeout)
        return proc.returncode == 0, proc.stdout + proc.stderr

    def test(self, directory: Path, extra_env=None):
        from ..adapters.defects4j import d4j_env
        from ..process import run_process
        from ..tools import tool_path
        env = d4j_env();env.update(extra_env or {})
        for name in ('failing_tests', 'all_tests'):(directory / name).unlink(missing_ok=True)
        proc = run_process([str(tool_path('defects4j')), 'test'] + (['-r'] if self.relevant_only else []), cwd=directory, env=env, timeout=self.timeout)
        if proc.returncode:raise RuntimeError('defects4j test failed: ' + (proc.stdout + proc.stderr)[-2000:])
        return self._failing(directory / 'failing_tests'), self._tests(directory / 'all_tests')

    def test_single(self, directory: Path, test: str, extra_env=None):
        """Run one `Class::method` test in an already compiled copy."""
        from ..adapters.defects4j import d4j_env
        from ..process import run_process
        from ..tools import tool_path
        env = d4j_env();env.update(extra_env or {})
        proc = run_process([str(tool_path('defects4j')), 'test', '-t', test], cwd=directory, env=env, timeout=self.timeout)
        if proc.returncode:raise RuntimeError('defects4j test -t failed: ' + (proc.stdout + proc.stderr)[-2000:])

    def baseline(self, output: Path):
        """Outcomes of the uninstrumented buggy code, computed once per runner."""
        if self._baseline is None:
            copy = output / ('baseline-' + uuid.uuid4().hex[:12])
            try:
                self.copy(copy)
                ok, log = self.compile(copy)
                if not ok:raise RuntimeError('Baseline compile failed: ' + log[-1500:])
                failing, executed = self.test(copy)
            finally:
                shutil.rmtree(copy, ignore_errors=True)
            names = output / 'executed-tests.txt'
            names.write_text(''.join(t.replace('::', '#') + '\n' for t in sorted(executed)))
            self._baseline = {'failing': failing, 'executed': executed, 'names_file': names}
        return self._baseline


def old_type_resolver(bundle):
    """Resolve Java static types of \\old operands at method entry via JavaParser."""
    from ..tools import java_analysis
    def resolve(method, expressions, output=None):
        if not expressions:return []
        try:
            response = java_analysis({'operation': 'types', 'file': method.file, 'method': method.signature, 'source_roots': bundle.source_roots,
                                      'classpath': bundle.classpath, 'expressions': expressions}, output or Path(bundle.workspace).parent / 'runtime-types')
        except Exception:
            return [None] * len(expressions)
        return [item.get('type') if 'type' in item else None for item in response['types']]
    return resolve
