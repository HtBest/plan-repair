"""Static entry harness for one JUnit 3/4 test method.

WALA needs a single entry method that performs the test's lifecycle: create
the test instance, run setup, then call the test. JUnit itself is reflective,
so it is replaced by an explicit generated class. Custom runners and rules are
rejected (MockitoJUnitRunner is modelled as MockitoAnnotations.initMocks).
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import uuid

from .source import SourceIndex
from .tools import run


# Calls a no-argument method (any access) declared by the object's class or a superclass.
CALL = (" static void call(Object o, String n) throws Throwable {\n"
        "  for (Class<?> c = o.getClass(); c != null; c = c.getSuperclass()) {\n"
        "   java.lang.reflect.Method m;\n"
        "   try { m = c.getDeclaredMethod(n); } catch (NoSuchMethodException e) { continue; }\n"
        "   m.setAccessible(true);\n"
        "   try { m.invoke(o); } catch (java.lang.reflect.InvocationTargetException e) { throw e.getCause(); }\n"
        "   return;\n"
        "  }\n"
        "  throw new NoSuchMethodException(n);\n"
        " }\n")


def inherited_public(index: SourceIndex, chain: list[str], name: str) -> bool:
    """Is the nearest declaration of the no-argument method `name` in the class chain public?"""
    for owner in chain:
        for m in index.lookup(owner, name):
            if not m.parameters:
                return "public" in m.modifiers
    return False


def harness(index: SourceIndex, test_class: str, test_name: str, classpath: list[str], output: Path, javac: str) -> tuple[str, str]:
    """Compile a harness; return (class directory, bytecode entry signature)."""
    info = index.types.get(test_class)
    if info is None:
        raise ValueError("test class source unavailable: " + test_class)
    methods = [m for m in index.methods.values() if m.owner == test_class]
    source = next((m.data for m in methods), None) or Path(info.file).read_bytes()
    class_text = source.decode(errors="replace")
    mockito = bool(re.search(r"@RunWith\(\s*(?:org\.mockito\.runners\.)?MockitoJUnitRunner\.class\s*\)", class_text))
    checked = re.sub(r"@RunWith\(\s*(?:org\.mockito\.runners\.)?MockitoJUnitRunner\.class\s*\)", "", class_text)
    if re.search(r"@(?:Rule|ClassRule|RunWith|Parameterized)\b", checked):
        raise ValueError("custom JUnit runner or rule")
    constructors = [m for m in methods if m.name == "<init>"]
    arguments = ""
    if constructors and not any(not m.parameters for m in constructors):
        if any(list(m.parameters.values()) == ["java.lang.String"] for m in constructors):
            arguments = '"' + test_name + '"'
        else:
            raise ValueError("test constructor cannot be reproduced")
    lifecycle = ["org.mockito.MockitoAnnotations.initMocks(h);"] if mockito else []
    chain, current = [], test_class
    while current and current not in chain and current in index.types:
        chain.append(current)
        current = index.types[current].superclass
    for owner in reversed(chain):
        for m in index.methods.values():
            if m.owner != owner or m.name == "<init>":
                continue
            header = m.declaration
            if re.search(r"@(?:org\.junit\.)?BeforeClass\b", header):
                lifecycle.insert(0, owner + "." + m.name + "();")
            elif re.search(r"@(?:org\.junit\.)?Before\b", header):
                lifecycle.append("h." + m.name + "();")
    if index.lookup(test_class, "setUp") and not any("setUp" in step for step in lifecycle):
        lifecycle.append("h.setUp();")
    package = test_class.rsplit(".", 1)[0] if "." in test_class else ""
    name = "SpecRepairHarness_" + uuid.uuid4().hex[:12]
    directory = output / "harness"
    directory.mkdir(parents=True, exist_ok=False)
    header = ("package " + package + ";\n") if package else ""
    final = "final" in info.declaration.split()
    if final:
        # A final class cannot be extended. A same-package harness can call its own protected methods, but not
        # protected ones inherited from a class in another package (e.g. AbstractTestCase.setUp): those go
        # through reflection.
        steps = []
        for step in lifecycle:
            called = re.fullmatch(r"h\.(\w+)\(\);", step)
            steps.append("call(h, \"" + called.group(1) + "\");" if called and not inherited_public(index, chain, called.group(1)) else step)
        body = (" public static void entry() throws Throwable { " + test_class + " h = new " + test_class + "(" + arguments + "); "
                + " ".join(steps) + " h." + test_name + "(); }\n" + CALL)
        text = header + "public class " + name + " {\n" + body + "}\n"
    else:
        text = (header + "public class " + name + " extends " + test_class + " {\n public " + name + "() { super(" + arguments + "); }\n"
                + " public static void entry() throws Throwable { " + name + " h = new " + name + "(); " + " ".join(lifecycle)
                + " h." + test_name + "(); }\n}\n")
    path = directory / (name + ".java")
    path.write_text(text)
    proc = run([javac, "-g", "-nowarn", "-classpath", os.pathsep.join(classpath), "-d", str(directory), str(path)], cwd=directory, timeout=120)
    (directory / "compile.txt").write_text(proc.stdout + proc.stderr)
    if proc.returncode:
        raise ValueError("harness compilation failed: " + proc.stderr[-1500:])
    return str(directory), ((package + ".") if package else "") + name + ".entry()V"
