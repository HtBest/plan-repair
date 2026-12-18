"""Step 4 runtime check: run the bug's tests on the buggy program with the clauses compiled in.

Each checkable clause is evaluated where it applies: requires and the `when` of
signals at method entry, condition after a normal return, a signals clause on the
way out, internal conditions at their anchor. The failing tests and the tests of
the specified classes run once; per clause the outcome is

  exposes            violated on a failing test, never on a passing one, and held at least once
  never_held         violated on a failing test and never held anywhere (says nothing about the failure)
  violated_passing   violated on a test that passes (the clause is wrong there)
  holds              evaluated, never violated
  not_reached        never evaluated (or only with errors)

When the method throws, the exception is checked against every signals clause whose
`when` held; a signals clause with `when: false` ("never throws X") is violated by X;
a test-derived exit clause (`!fromTestN || ...`) whose guard held is violated, since
the test requires a result for that input; any other exit clause is recorded as
aborted (the method threw before it could be checked), which is reported, not
counted as a violation.

Constructors get the same checks inserted into their bodies (after an explicit
super/this call); static initializers are not instrumented.

Instrumentation does not change the program: a specified method keeps its body
under a new name and gets a wrapper with the old signature; every evaluation runs
inside try/catch with nested checks switched off. Clauses whose instrumentation
does not compile are reported as not run. No fixed version, patch or ground-truth
location is used: only the buggy checkout and Defects4J's failing-test list.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from .check import RUNTIME_LOG, Javac, Unit, _fragment, _rename, code, ghost, java_text
from .source import walk
from .spec import EXIT_FIELDS, checkable, clauses, from_test, text_of
from .tools import JAVAC_ENCODING, WORK, run

TIMEOUT = int(os.environ.get("SPECREPAIR_RUNTIME_TIMEOUT", "1200"))
MAX_TEST_CLASSES = int(os.environ.get("SPECREPAIR_RUNTIME_TEST_CLASSES", "15"))
SPECTRUM_TEST_CLASSES = int(os.environ.get("SPECREPAIR_SPECTRUM_TEST_CLASSES", "30"))
COVERING_CLASSES = 5          # per method: the test classes that ran it most often (Step 1's spectrum)
JUNIT = WORK / "defects4j/framework/projects/lib/junit-4.12-hamcrest-1.3.jar"
PRIMITIVE_DEFAULTS = {"boolean": "false", "char": "(char) 0", "byte": "(byte) 0", "short": "(short) 0", "int": "0", "long": "0L",
                      "float": "0f", "double": "0d"}
PREFIX = "__sr_"

LOG_SOURCE = """package org.specrepair.rt;

/** Clause outcomes per test, appended to the file in -Dspecrepair.log (written by specrepair.runtime). */
public final class Log {
    private static final int N = Integer.getInteger("specrepair.clauses", 0);
    private static final long[] HOLD = new long[N], VIOLATE = new long[N], ERROR = new long[N], ABORT = new long[N];
    private static final ThreadLocal<int[]> DEPTH = new ThreadLocal<int[]>() { protected int[] initialValue() { return new int[1]; } };
    private static String test = "";
    private static java.io.Writer out;

    /** False while a check is already being evaluated on this thread: checks inside checks are skipped. */
    public static boolean begin() { int[] d = DEPTH.get(); if (d[0] != 0) return false; d[0] = 1; return true; }
    public static void end() { DEPTH.get()[0] = 0; }
    public static synchronized void check(int id, boolean holds) { if (id < N) { if (holds) HOLD[id]++; else VIOLATE[id]++; } }
    public static synchronized void error(int id) { if (id < N) ERROR[id]++; }
    /** The method threw before this exit clause could be checked. */
    public static synchronized void abort(int id) { if (id < N) ABORT[id]++; }
    public static synchronized void test(String name) { flush(); test = name; }
    /** Is t of the named class or a subclass (fully qualified, or a simple name)? Needs no import of the type. */
    public static boolean isA(Throwable t, String name) {
        for (Class<?> c = t.getClass(); c != null; c = c.getSuperclass()) {
            if (c.getName().replace('$', '.').equals(name) || (name.indexOf('.') < 0 && c.getSimpleName().equals(name))) return true;
        }
        return false;
    }
    public static synchronized void result(String name, String status) { write("#" + status + "\\t" + name + "\\n"); }
    public static synchronized void close() { flush(); try { if (out != null) out.close(); } catch (java.io.IOException e) { } }

    private static void flush() {
        StringBuilder b = new StringBuilder();
        for (int i = 0; i < N; i++) {
            if (HOLD[i] + VIOLATE[i] + ERROR[i] + ABORT[i] > 0) {
                b.append(test).append('\\t').append(i).append('\\t').append(HOLD[i]).append('\\t').append(VIOLATE[i]).append('\\t').append(ERROR[i])
                 .append('\\t').append(ABORT[i]).append('\\n');
                HOLD[i] = 0; VIOLATE[i] = 0; ERROR[i] = 0; ABORT[i] = 0;
            }
        }
        if (b.length() > 0) write(b.toString());
    }

    private static void write(String s) {
        try {
            if (out == null) out = new java.io.FileWriter(System.getProperty("specrepair.log"), true);
            out.write(s);
            out.flush();
        } catch (java.io.IOException e) { }
    }
}
"""

RUNNER_SOURCE = """package org.specrepair.rt;

import org.junit.runner.Description;
import org.junit.runner.JUnitCore;
import org.junit.runner.Request;
import org.junit.runner.notification.Failure;
import org.junit.runner.notification.RunListener;

/** Runs whole test classes with JUnitCore, telling Log which test is running and how it ended. */
public final class Runner {
    public static void main(String[] classes) {
        JUnitCore core = new JUnitCore();
        final java.util.Set<String> failed = new java.util.HashSet<String>();
        core.addListener(new RunListener() {
            public void testStarted(Description d) { Log.test(name(d)); }
            public void testFailure(Failure f) { failed.add(name(f.getDescription())); }
            public void testAssumptionFailure(Failure f) { failed.add(name(f.getDescription())); }
            public void testFinished(Description d) { String n = name(d); Log.result(n, failed.contains(n) ? "fail" : "pass"); Log.test(""); }
        });
        for (String c : classes) {
            try { core.run(Request.aClass(Class.forName(c))); }
            catch (Throwable t) { Log.result(c + " " + String.valueOf(t).replace('\\t', ' ').replace('\\n', ' '), "error"); }
        }
        Log.close();
        System.exit(0);
    }

    /** Class::method from the display name "method(Class)", which every JUnit 4 version has (getClassName came in 4.6). */
    static String name(Description d) {
        String s = d.getDisplayName();
        int i = s.lastIndexOf('(');
        return i > 0 && s.endsWith(")") ? s.substring(i + 1, s.length() - 1) + "::" + s.substring(0, i) : s;
    }
}
"""

# JUnit 5/6 (Jupiter, and JUnit 4 through Vintage when present): the same Log protocol through the JUnit Platform launcher.
RUNNER5_SOURCE = """package org.specrepair.rt;

import org.junit.platform.engine.TestExecutionResult;
import org.junit.platform.engine.TestSource;
import org.junit.platform.engine.discovery.DiscoverySelectors;
import org.junit.platform.engine.support.descriptor.MethodSource;
import org.junit.platform.launcher.Launcher;
import org.junit.platform.launcher.TestExecutionListener;
import org.junit.platform.launcher.TestIdentifier;
import org.junit.platform.launcher.core.LauncherDiscoveryRequestBuilder;
import org.junit.platform.launcher.core.LauncherFactory;

/** Runs whole test classes on the JUnit Platform, telling Log which test is running and how it ended. */
public final class Runner5 {
    public static void main(String[] classes) {
        Launcher launcher = LauncherFactory.create();
        TestExecutionListener listener = new TestExecutionListener() {
            public void executionStarted(TestIdentifier id) { if (id.isTest()) Log.test(name(id)); }
            public void executionFinished(TestIdentifier id, TestExecutionResult r) {
                if (id.isTest()) { Log.result(name(id), r.getStatus() == TestExecutionResult.Status.SUCCESSFUL ? "pass" : "fail"); Log.test(""); }
            }
        };
        for (String c : classes) {
            try { launcher.execute(LauncherDiscoveryRequestBuilder.request().selectors(DiscoverySelectors.selectClass(c)).build(), listener); }
            catch (Throwable t) { Log.result(c + " " + String.valueOf(t).replace('\\t', ' ').replace('\\n', ' '), "error"); }
        }
        Log.close();
        System.exit(0);
    }

    /** Class::method; parameterized and repeated invocations share their method's name. */
    static String name(TestIdentifier id) {
        TestSource s = id.getSource().orElse(null);
        if (s instanceof MethodSource) { MethodSource m = (MethodSource) s; return m.getClassName() + "::" + m.getMethodName(); }
        return id.getDisplayName();
    }
}
"""


def junit_first(classpath: list[str]) -> list[str]:
    """The Defects4J JUnit 4.12 jar ahead of the project's own: some projects ship a JUnit too old for the runner."""
    return ([str(JUNIT)] if JUNIT.exists() else []) + [p for p in classpath if p != str(JUNIT)]


def test_directory(co) -> Path:
    """Where the tests run: the workspace, or (Maven, as surefire does) the module of the first test root."""
    roots = getattr(co, "test_roots", None)
    if roots and Path(roots[0]).parts[-3:] == ("src", "test", "java"):
        return Path(roots[0]).parents[2]
    return co.workspace


def platform(classpath: list[str]) -> bool:
    """Run the tests on the JUnit Platform (the classpath has its launcher: see defects4j.platform_jars)."""
    return any(os.path.basename(p).startswith("junit-platform-launcher-") for p in classpath)


def runner_command(co, build_classes: Path) -> tuple[list[str], str]:
    """(classpath, main class) for running test classes with Log; JUnit 4's JUnitCore unless the Platform is there."""
    if platform(co.classpath):
        return [str(build_classes)] + list(co.classpath), "org.specrepair.rt.Runner5"
    return [str(build_classes)] + junit_first(co.classpath), "org.specrepair.rt.Runner"


# --- instrumentation -----------------------------------------------------------------------

def _piece(text: str, node) -> str:
    return text[node.start_byte:node.end_byte] if node is not None else ""


def _ghost_parts(body: str) -> list[tuple[str, str, str]] | None:
    """(type, name, initializer) of ghost declarations; None if they are not plain local declarations."""
    data, tree = _fragment(body, True)
    found = []
    for n in walk(tree.root_node):
        if n.type != "local_variable_declaration":
            continue
        kind = data[n.child_by_field_name("type").start_byte:n.child_by_field_name("type").end_byte].decode()
        for d in n.named_children:
            if d.type != "variable_declarator":
                continue
            value = d.child_by_field_name("value")
            if kind == "var" or value is None:
                return None
            dims = d.child_by_field_name("dimensions")
            found.append((kind + (data[dims.start_byte:dims.end_byte].decode() if dims is not None else ""),
                          data[d.child_by_field_name("name").start_byte:d.child_by_field_name("name").end_byte].decode(),
                          " ".join(data[value.start_byte:value.end_byte].decode().split())))
    return found


def wrapper(javac: Javac, spec: dict, ids: dict[str, int]) -> tuple[list[tuple], str] | str:
    """Edits that rename the method and add a checking wrapper, and the file; or why that is not possible.

    `ids` maps the spec's requires/signals/condition/ensures clause IDs to runtime clause numbers. A constructor
    keeps its name and gets the checks inside its body instead.
    """
    method = javac.index.methods.get(spec["method"])
    if method is None:
        return "method not found in the checkout"
    if method.name == "<clinit>":
        return "static initializers are not instrumented"
    node, text = method.node, javac.source(method.file)
    body, name = node.child_by_field_name("body"), node.child_by_field_name("name")
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    words = _piece(text, modifiers).split()
    if body is None or "abstract" in words or "native" in words:
        return "the method has no body"
    parts = _parts(spec, ids, PREFIX + "ret")
    if isinstance(parts, str):
        return parts
    if method.name == "<init>":
        return constructor_edits(text, body, parts), method.file
    simple = _piece(text, name)
    original = PREFIX + "orig_" + simple
    edits = [(name.start_byte, name.end_byte, 0, original)]
    # The renamed original overrides nothing.
    for a in (modifiers.named_children if modifiers is not None else []):
        if a.type in ("marker_annotation", "annotation") and _piece(text, a.child_by_field_name("name")).split(".")[-1] == "Override":
            edits.append((a.start_byte, a.end_byte, 0, ""))
    parameters = node.child_by_field_name("parameters")
    formals = [p for p in (parameters.named_children if parameters is not None else []) if p.type in ("formal_parameter", "spread_parameter")]
    arguments = []
    for p in formals:
        declarator = p.child_by_field_name("name") or next((c.child_by_field_name("name") for c in p.named_children if c.type == "variable_declarator"), None)
        arguments.append(_piece(text, declarator))
    returns = _piece(text, node.child_by_field_name("type")) + _piece(text, node.child_by_field_name("dimensions"))
    void = returns.strip() == "void"
    throws = next((c for c in node.children if c.type == "throws"), None)
    ret = PREFIX + "ret"
    declarations, entry, on_throw, on_return = parts
    lines = [" ".join(p for p in (_piece(text, modifiers), _piece(text, node.child_by_field_name("type_parameters")), returns,
                                  simple + _piece(text, parameters), _piece(text, throws)) if p) + " {"]
    lines += declarations + entry
    if not void:
        lines.append(returns + " " + ret + ";")
    lines += ["try {", ("" if void else ret + " = ") + original + "(" + ", ".join(arguments) + ");",
              "} catch (Throwable " + PREFIX + "x) {"] + on_throw + ["throw " + PREFIX + "x;", "}"]
    lines += on_return + ([] if void else ["return " + ret + ";"]) + ["}"]
    edits.append((node.end_byte, node.end_byte, 0, "\n" + "\n".join(lines) + "\n"))
    return edits, method.file


def _parts(spec: dict, ids: dict[str, int], ret: str) -> tuple[list[str], list[str], list[str], list[str]] | str:
    """Java lines of a spec's checks: (declarations, entry checks, checks on an exception in `__sr_x`, checks on a normal
    return with the result in `ret`); or why they cannot be built."""
    log = RUNTIME_LOG
    declarations = ["boolean " + PREFIX + "on = " + log + ".begin();", "boolean " + PREFIX + "pre = true;"]
    pre = ghost(spec, "pre-ghost")
    pre_parts = _ghost_parts(pre) if pre else []
    if pre_parts is None:
        return "pre-ghost declarations it cannot evaluate separately"
    declarations += [kind + " " + var + " = " + PRIMITIVE_DEFAULTS.get(kind, "null") + ";" for kind, var, _ in pre_parts]
    entry, signals, conditions, never, on_exception = [], [], [], [], []
    for cid, field_name, clause in clauses(spec):
        if cid not in ids:
            continue
        number = str(ids[cid])
        if field_name == "requires":
            entry.append("try { " + log + ".check(" + number + ", (" + code(java_text(text_of(clause))) + ")); } catch (Throwable " + PREFIX + "t) { "
                         + log + ".error(" + number + "); }")
        elif field_name == "signals" and never_throws(clause):
            never.append((number, str(clause.get("exception", "java.lang.Throwable"))))
        elif field_name == "signals":
            flag = PREFIX + "w" + number
            declarations.append("boolean " + flag + " = false;")
            entry.append("try { " + flag + " = (" + code(java_text(clause.get("when", "true"))) + "); } catch (Throwable " + PREFIX + "t) { "
                         + log + ".error(" + number + "); }")
            signals.append((number, flag, str(clause.get("exception", "java.lang.Throwable"))))
        elif field_name in EXIT_FIELDS:
            conditions.append((number, code(java_text(text_of(clause)))))
            guard = TEST_GUARD.match(text_of(clause)) if from_test(clause) else None
            on_exception.append((number, guard.group(1) if guard else None))
    block = ["if (" + PREFIX + "on) { try {"]
    if pre_parts:
        block.append("try { " + " ".join(var + " = (" + value + ");" for _, var, value in pre_parts) + " } catch (Throwable " + PREFIX + "t) { "
                     + PREFIX + "pre = false; }")
    block += entry + ["} finally { " + log + ".end(); } }"]
    on_throw = ["if (" + PREFIX + "on && " + log + ".begin()) { try {"]
    on_throw += ["if (" + flag + ") " + log + ".check(" + number + ", " + log + ".isA(" + PREFIX + "x, \"" + exception.replace('"', "") + "\"));"
                 for number, flag, exception in signals]
    on_throw += ["if (" + log + ".isA(" + PREFIX + "x, \"" + exception.replace('"', "") + "\")) " + log + ".check(" + number + ", false);"
                 for number, exception in never]
    # A test-derived clause whose guard held: the test requires a result for this input, so the exception violates it.
    on_throw += [("if (" + PREFIX + "pre && " + guard + ") " + log + ".check(" + number + ", false);") if guard else
                 ("if (" + PREFIX + "pre) " + log + ".abort(" + number + ");") for number, guard in on_exception]
    on_throw += ["} finally { " + log + ".end(); } }"]
    on_return = ["if (" + PREFIX + "on && " + log + ".begin()) { try {"]
    post = ghost(spec, "post-ghost")
    post_code = " ".join(_rename(post, "ret", ret).split()) + " " if post else ""
    for number, expression in conditions:
        on_return.append("if (!" + PREFIX + "pre) " + log + ".error(" + number + "); else try { " + post_code + log + ".check(" + number + ", ("
                         + _rename(expression, "ret", ret) + ")); } catch (Throwable " + PREFIX + "t) { " + log + ".error(" + number + "); }")
    on_return += ["if (" + flag + ") " + log + ".check(" + number + ", false);" for number, flag, _ in signals]
    on_return += [log + ".check(" + number + ", true);" for number, _ in never]
    on_return += ["} finally { " + log + ".end(); } }"]
    return declarations, block, on_throw, on_return


TEST_GUARD = re.compile(r"^\s*!\s*\(?\s*(fromTest\d+)\s*\)?\s*\|\|")


def never_throws(clause) -> bool:
    """A signals clause with `when: false`: the method must never throw the exception."""
    return isinstance(clause, dict) and str(clause.get("when", "")).strip().strip("()").strip() == "false"


def _returns(node) -> list:
    """`return` statements of a constructor body (not those of lambdas or nested classes)."""
    found = []
    for child in node.named_children:
        if child.type == "return_statement":
            found.append(child)
        elif child.type not in ("lambda_expression", "class_body", "class_declaration", "interface_declaration", "enum_declaration"):
            found += _returns(child)
    return found


def constructor_edits(text: str, body, parts: tuple) -> list[tuple]:
    """Checks inserted into a constructor body: entry checks after an explicit super/this call, the rest of the body in
    try/catch for signals, normal-exit checks before each `return` and at the end."""
    declarations, entry, on_throw, on_return = parts
    statements = [c for c in body.named_children if c.type not in ("line_comment", "block_comment")]
    start = statements[0].end_byte if statements and statements[0].type == "explicit_constructor_invocation" else body.start_byte + 1
    exit_code = " ".join(on_return)
    edits = [(start, start, 0, "\n" + "\n".join(declarations + entry) + "\ntry {\n")]
    for r in _returns(body):
        edits.append((r.start_byte, r.start_byte, 0, "{ " + exit_code + " "))
        edits.append((r.end_byte, r.end_byte, 0, " }"))
    close = body.end_byte - 1
    edits.append((close, close, 0, "\n" + exit_code + "\n} catch (Throwable " + PREFIX + "x) {\n" + " ".join(on_throw) + "\nthrow " + PREFIX + "x;\n}\n"))
    return edits


def apply(text: str, edits: list[tuple]) -> str:
    """Apply (start, end, priority, replacement) edits; insertions at one offset go in priority order."""
    out, position = [], 0
    for start, end, _, replacement in sorted(edits, key=lambda e: (e[0], e[2])):
        out.append(text[position:start] + replacement)
        position = max(position, end)
    out.append(text[position:])
    return "".join(out)


class Build:
    """Instrumented class files for a set of clauses, compiled file by file next to the runtime classes."""

    def __init__(self, javac: Javac, work: Path):
        self.javac, self.work = javac, work
        self.classes = work / "classes"
        self.runs = 0
        shutil.rmtree(work, ignore_errors=True)
        self.classes.mkdir(parents=True)

    def compile(self, sources: dict[str, str], output: Path) -> str:
        """javac over named sources into `output`; the error text, or "" on success."""
        self.runs += 1
        directory = self.work / ("javac-" + str(self.runs))
        directory.mkdir(parents=True)
        paths = []
        for name, text in sources.items():
            path = directory / name
            path.write_bytes(text.encode("latin-1", errors="replace"))
            paths.append(str(path))
        output.mkdir(parents=True, exist_ok=True)
        classpath = [str(self.classes)] + junit_first(self.javac.classpath)
        proc = run([self.javac.javac, "-J-Duser.language=en", "-encoding", JAVAC_ENCODING, "-proc:none", "-nowarn", "-implicit:none",
                    "-d", str(output), "-cp", os.pathsep.join(classpath)] + paths, cwd=directory, timeout=300)
        (directory / "javac-output.txt").write_text(proc.stdout + proc.stderr)
        return "" if proc.returncode == 0 else (proc.stderr or proc.stdout)[-2000:]

    def file(self, file: str, groups: dict[Any, list[tuple]]) -> tuple[set, dict[Any, str]]:
        """Compile one source file with as many groups of edits as compile; (kept groups, errors of dropped ones)."""
        source = self.javac.source(file)
        name = Path(file).name

        def attempt(keys) -> str:
            out = self.work / ("try-" + str(self.runs + 1))
            error = self.compile({name: apply(source, [e for k in keys for e in groups[k]])}, out)
            if not error:
                for path in out.rglob("*.class"):
                    target = self.classes / path.relative_to(out)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)
            shutil.rmtree(out, ignore_errors=True)
            return error

        keys = list(groups)
        error = attempt(keys)
        if not error:
            return set(keys), {}
        # Find the groups that compile on their own, then keep adding them while the file still compiles.
        dropped, kept = {}, []
        for key in keys:
            alone = attempt([key]) if len(keys) > 1 else error
            if alone:
                dropped[key] = alone
            else:
                if kept and attempt(kept + [key]):
                    dropped[key] = "compiles alone but not together with the other checks of the file"
                    attempt(kept)
                    continue
                kept.append(key)
        return set(kept), dropped


def instrument(javac: Javac, specs: list[dict], ready: list[set[str]], build: Build) -> tuple[list[tuple[int, str]], dict]:
    """Compile the clauses in `ready` (per spec) into `build`; ([(spec index, clause ID)] by number, not-run reasons)."""
    numbers: list[tuple[int, str]] = []
    reasons: dict[tuple[int, str], str] = {}
    per_file: dict[str, dict[Any, list[tuple]]] = {}
    members: dict[Any, list[tuple[int, str]]] = {}
    for i, spec in enumerate(specs):
        ids = {}
        for cid, field_name, clause in clauses(spec):
            if cid not in ready[i] or not checkable(clause):
                continue
            if field_name == "internal-conditions":
                number = len(numbers)
                unit = Unit(clause["location"].get("method", ""))
                located = javac.index.methods.get(clause["location"].get("method"))
                why = "location.method not found" if located is None else javac.internal(cid, clause, unit, 900 + number, record=number)
                if why:
                    reasons[(i, cid)] = why
                    continue
                numbers.append((i, cid))
                key = ("internal", i, cid)
                per_file.setdefault(located.file, {})[key] = [(o, o, p, "\n" + "\n".join(l for l, _ in lines) + "\n")
                                                             for o, p, _, lines in unit.insertions]
                members[key] = [(i, cid)]
            else:
                ids[cid] = len(numbers)
                numbers.append((i, cid))
        if not ids:
            continue
        made = wrapper(javac, spec, ids)
        if isinstance(made, str):
            reasons.update({(i, cid): made for cid in ids})
            continue
        edits, file = made
        imports = [line.strip() for line in ghost(spec, "import").splitlines() if line.strip()]
        if imports:
            edits.append((javac._import_offset(file), javac._import_offset(file), -1,
                          "\n" + "\n".join("import " + l.removeprefix("import").strip().rstrip(";") + ";" for l in imports) + "\n"))
        key = ("method", i)
        per_file.setdefault(file, {})[key] = edits
        members[key] = [(i, cid) for cid in sorted(ids, key=ids.get)]
    for file, groups in per_file.items():
        _, dropped = build.file(file, groups)
        for key, error in dropped.items():
            reasons.update({member: "instrumentation does not compile: " + error[-300:] for member in members[key]})
    return numbers, reasons


# --- running -------------------------------------------------------------------------------

def test_classes(javac: Javac, specs: list[dict], triggers: list[str], test_root: str, covering: dict | None = None) -> list[str]:
    """The failing tests' classes, then the test classes Step 1 saw running the specified methods (`covering`: signature
    -> classes), then tests named after the specified methods' classes (FooTest, TestFoo)."""
    first = [c for spec in specs for c in (covering or {}).get(spec["method"], [])]
    owners = []
    for spec in specs:
        method = javac.index.methods.get(spec["method"])
        if method is not None:
            owners.append(method.binary_owner.split("$")[0])
        for _, field_name, clause in clauses(spec):
            if field_name == "internal-conditions" and javac.index.methods.get(clause["location"].get("method")):
                owners.append(javac.index.methods[clause["location"]["method"]].binary_owner.split("$")[0])
    return named_tests(javac.index, owners, triggers, test_root, first)


def named_tests(index, owners: list[str], triggers: list[str], test_root: str, first: list[str] = (), limit: int = MAX_TEST_CLASSES) -> list[str]:
    """The failing tests' classes, then `first`, then test classes named after `owners` (FooTest, TestFoo), at most
    `limit` more."""
    found = list(dict.fromkeys(t.split("::")[0] for t in triggers))
    found += [c for c in dict.fromkeys(first) if c not in found and c in index.types]
    for owner in dict.fromkeys(owners):
        package, _, simple = owner.rpartition(".")
        for name in ((package + "." if package else "") + simple + "Test", (package + "." if package else "") + "Test" + simple):
            info = index.types.get(name)
            if info is not None and str(info.file).startswith(test_root) and name not in found:
                found.append(name)
    return found[:len(dict.fromkeys(t.split("::")[0] for t in triggers)) + limit]


def mentioning(index, owners: list[str], test_root: str) -> list[str]:
    """Test classes whose source names one of `owners` by its simple name (most mentions first)."""
    simple = {o.rsplit(".", 1)[-1].split("$")[0] for o in owners}
    pattern = re.compile(r"\b(" + "|".join(re.escape(s) for s in sorted(simple)) + r")\b") if simple else None
    if pattern is None:
        return []
    by_owner: dict[str, list] = {}
    for m in index.methods.values():
        if str(m.file).startswith(test_root):
            by_owner.setdefault(m.owner, []).append(m)
    counts = {}
    for name, members in by_owner.items():
        if name not in index.types or not any(m.name.startswith("test") or "@Test" in m.source for m in members):
            continue
        hits = sum(len(pattern.findall(m.source)) for m in members)
        if hits:
            counts[name] = hits
    return sorted(counts, key=lambda n: -counts[n])


def ensure_tests(co) -> str:
    """Compile the tests if a failing test's class file is missing (`defects4j compile` leaves some projects, e.g.
    Mockito, without them); returns what was done, or ""."""
    from .defects4j import d4j
    missing = [t for t in co.triggers if not any((Path(d) / (t.split("::")[0].replace(".", "/") + ".class")).exists()
                                                 for d in getattr(co, "test_class_dirs", None) or [co.test_classes])]
    if not missing:
        return ""
    proc = d4j(["test", "-t", missing[0]], co.workspace)
    return "compiled the tests with defects4j test -t " + missing[0] + (" (exit " + str(proc.returncode) + ")" if proc.returncode else "")


def runtime_classes(build: Build) -> str:
    """Compile Log and Runner into the build; the error text or ""."""
    sources = {"Log.java": LOG_SOURCE, "Runner.java": RUNNER_SOURCE}
    if platform(build.javac.classpath):
        sources["Runner5.java"] = RUNNER5_SOURCE
    return build.compile(sources, build.classes)


def read_log(path: Path) -> tuple[dict[str, str], list[tuple[str, int, int, int, int, int]]]:
    """(test -> pass|fail|error, [(test, number, holds, violations, errors, aborts)])."""
    status, counts = {}, []
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        parts = line.split("\t")
        if line.startswith("#") and len(parts) == 2:
            status[parts[1]] = parts[0][1:]
        elif len(parts) in (5, 6) and parts[1].isdigit():
            counts.append((parts[0], int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5]) if len(parts) == 6 else 0))
    return status, counts


def outcomes(numbers: list[tuple[int, str]], status: dict[str, str], counts: list, triggers: list[str]) -> tuple[dict, str]:
    """Per (spec index, clause ID): outcome and evidence; and a note on the run.

    A clause violated on a failing test exposes the failure only if it also held at
    least once (on any test): one that never holds anywhere (e.g. `ret == new X()`)
    says nothing about the failure and is reported as `never_held`.
    """
    failing = {t for t in triggers if status.get(t) == "fail"}
    passing = {t for t, s in status.items() if s == "pass" and t not in triggers}
    note = "" if failing else "no failing test failed under instrumentation; exposes/violated cannot be told apart"
    by_number: dict[int, dict] = {n: {"holds": 0, "holds_failing": 0, "holds_passing": 0, "violated_failing": [], "violated_passing": [],
                                      "held_failing": [], "aborted_failing": [], "errors": 0, "tests": 0} for n in range(len(numbers))}
    for test, number, holds, violations, errors, *rest in counts:
        if number not in by_number or test not in failing | passing:
            continue
        row = by_number[number]
        row["holds"] += holds
        row["holds_failing" if test in failing else "holds_passing"] += holds
        if holds and test in failing and test not in row["held_failing"]:
            row["held_failing"].append(test)
        if rest and rest[0] and test in failing and test not in row["aborted_failing"]:
            row["aborted_failing"].append(test)
        row["errors"] += errors
        row["tests"] += bool(holds or violations)
        if violations:
            row["violated_failing" if test in failing else "violated_passing"].append(test)
    out = {}
    for number, key in enumerate(numbers):
        row = by_number[number]
        if not failing:
            outcome = "inconclusive"
        elif row["violated_passing"]:
            outcome = "violated_passing"
        elif row["violated_failing"] and not row["holds"]:
            outcome = "never_held"
        elif row["violated_failing"]:
            outcome = "exposes"
        elif row["holds"]:
            outcome = "holds"
        else:
            outcome = "not_reached"
        out[key] = dict(row, outcome=outcome, violated_failing=row["violated_failing"][:5], violated_passing=row["violated_passing"][:5])
    return out, note


def check_runtime(javac: Javac, specs: list[dict], ready: list[set[str]], work: Path, covering: dict | None = None) -> tuple[dict, dict]:
    """Run the bug's tests with the clauses in `ready` compiled in; ({(spec index, clause ID): result}, run summary).
    `covering`: signature -> test classes that ran the method in Step 1."""
    co = getattr(javac, "checkout", None)
    if co is None:
        return {}, {"status": "not run", "reason": "no checkout"}
    build = Build(javac, work)
    error = runtime_classes(build)       # first: the instrumented files refer to Log
    if error:
        return {}, {"status": "not run", "reason": "runtime classes do not compile: " + error[-500:]}
    numbers, reasons = instrument(javac, specs, ready, build)
    results = {key: {"outcome": "not_run", "reason": why} for key, why in reasons.items()}
    summary = {"clauses": len(numbers), "not_instrumented": sum(key in reasons for key in numbers)}
    if all(key in reasons for key in numbers):
        return results, dict(summary, status="nothing to run")
    prepared = ensure_tests(co)
    if prepared:
        summary["prepared"] = prepared
    classes = test_classes(javac, specs, co.triggers, co.test_prefixes, covering)
    log = work / "outcomes.tsv"
    classpath, main = runner_command(co, build.classes)
    argv = [co.java, "-Dspecrepair.log=" + str(log), "-Dspecrepair.clauses=" + str(len(numbers)), "-cp", os.pathsep.join(classpath),
            main] + classes
    summary.update(test_classes=classes)
    try:
        proc = run(argv, cwd=test_directory(co), timeout=TIMEOUT)
        (work / "runner-output.txt").write_text(proc.stdout[-200000:] + proc.stderr[-200000:])
        summary["status"] = "ran"
    except subprocess.TimeoutExpired:
        summary["status"] = "timed out after " + str(TIMEOUT) + " s (outcomes up to then)"
    status, counts = read_log(log)
    found, note = outcomes(numbers, status, counts, co.triggers)
    results.update({key: value for key, value in found.items() if key not in reasons})
    summary.update(tests_passed=sum(s == "pass" for s in status.values()), tests_failed=sum(s != "pass" for s in status.values()),
                   triggers_failed=sorted(t for t in co.triggers if status.get(t) == "fail"), note=note)
    return results, summary


# --- spectrum (Step 1) ----------------------------------------------------------------------

def entry_offset(method) -> int | None:
    """Where a hit counter goes: the start of the body (after an explicit super/this call); None without a body."""
    body = method.node.child_by_field_name("body")
    if body is None or method.name == "<clinit>":
        return None
    statements = [c for c in body.named_children if c.type not in ("line_comment", "block_comment")]
    return statements[0].end_byte if statements and statements[0].type == "explicit_constructor_invocation" else body.start_byte + 1


def spectrum(javac: Javac, signatures: list[str], work: Path) -> tuple[dict[str, dict], dict]:
    """Which tests execute each method: a hit counter at the start of every method in `signatures`, then one run of the
    failing tests' classes and the test classes named after the methods' classes.

    Returns ({signature: {failing, passing, ochiai}}, run summary). Ochiai = failing / sqrt(all failing * (failing +
    passing)): high for methods the failing tests run and few passing tests run. Uses the buggy checkout and the list of
    failing tests only.
    """
    co = getattr(javac, "checkout", None)
    if co is None:
        return {}, {"status": "not run", "reason": "no checkout"}
    build = Build(javac, work)
    error = runtime_classes(build)
    if error:
        return {}, {"status": "not run", "reason": "runtime classes do not compile: " + error[-500:]}
    per_file: dict[str, dict] = {}
    numbers: dict[str, int] = {}
    for signature in dict.fromkeys(signatures):
        method = javac.index.methods.get(signature)
        offset = entry_offset(method) if method is not None else None
        if offset is None:
            continue
        numbers[signature] = len(numbers)
        per_file.setdefault(method.file, {})[signature] = [(offset, offset, 0, " " + RUNTIME_LOG + ".check(" + str(numbers[signature]) + ", true); ")]
    dropped = 0
    for file, groups in per_file.items():
        _, failed = build.file(file, groups)
        for signature in failed:
            numbers.pop(signature, None)
            dropped += 1
    summary: dict[str, Any] = {"methods": len(numbers), "not_instrumented": dropped}
    if not numbers:
        return {}, dict(summary, status="nothing to run")
    prepared = ensure_tests(co)
    if prepared:
        summary["prepared"] = prepared
    owners = [javac.index.methods[s].binary_owner.split("$")[0] for s in numbers]
    # Tests named after the methods' classes, then those that mention them, so the spectrum sees most of the tests that run them.
    named = named_tests(javac.index, owners, co.triggers, co.test_prefixes, limit=SPECTRUM_TEST_CLASSES)
    classes = named_tests(javac.index, owners, co.triggers, co.test_prefixes, named + mentioning(javac.index, owners, co.test_prefixes),
                          limit=SPECTRUM_TEST_CLASSES)
    log = work / "outcomes.tsv"
    total = max(numbers.values()) + 1
    classpath, main = runner_command(co, build.classes)
    argv = [co.java, "-Dspecrepair.log=" + str(log), "-Dspecrepair.clauses=" + str(total), "-cp", os.pathsep.join(classpath), main] + classes
    summary["test_classes"] = classes
    try:
        proc = run(argv, cwd=test_directory(co), timeout=TIMEOUT)
        (work / "runner-output.txt").write_text(proc.stdout[-200000:] + proc.stderr[-200000:])
        summary["status"] = "ran"
    except subprocess.TimeoutExpired:
        summary["status"] = "timed out after " + str(TIMEOUT) + " s (hits up to then)"
    status, counts = read_log(log)
    failing = {t for t in co.triggers if status.get(t) == "fail"}
    passing = {t for t, s in status.items() if s == "pass" and t not in co.triggers}
    hits: dict[int, dict[str, set]] = {}
    for test, number, holds, *_ in counts:
        if holds and test in failing | passing:
            hits.setdefault(number, {"failing": set(), "passing": set()})["failing" if test in failing else "passing"].add(test)
    by_class: dict[int, dict[str, int]] = {}
    for number, row in hits.items():
        for test in row["failing"] | row["passing"]:
            name = test.split("::")[0]
            by_class.setdefault(number, {})[name] = by_class.setdefault(number, {}).get(name, 0) + 1
    scores = {}
    for signature, number in numbers.items():
        row = hits.get(number, {"failing": set(), "passing": set()})
        ef, ep = len(row["failing"]), len(row["passing"])
        ran = by_class.get(number, {})
        scores[signature] = {"failing": ef, "passing": ep,
                             "ochiai": round(ef / ((len(failing) * (ef + ep)) ** 0.5), 4) if ef and failing else 0.0,
                             "classes": sorted(ran, key=lambda c: -ran[c])[:COVERING_CLASSES]}
    summary.update(tests_failing=len(failing), tests_passing=len(passing))
    if not failing:
        summary["note"] = "no failing test failed under instrumentation; the spectrum is not used"
        return {}, summary
    return scores, summary
