"""Defects4J access and failing-test evidence: checkout, layout, coverage.

Ground-truth fault localization (buggy-lines, patches) is never read here;
it belongs to evaluation only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import xml.etree.ElementTree as ET

from .tools import WORK, run, tool_path

FRAME = re.compile(r"\bat\s+([\w.$]+)\.([\w$<>]+)\(([^:()]+):(\d+)\)")


def d4j_env() -> dict:
    env = dict(os.environ)
    cache = WORK / "runtime-cache"
    cache.mkdir(parents=True, exist_ok=True)
    env.setdefault("GRADLE_USER_HOME", str(cache / "gradle"))
    java_home = env.get("SPECREPAIR_D4J_JAVA_HOME") or env.get("JAVA_HOME")
    mac = Path("/Library/Java/JavaVirtualMachines/temurin-11.jdk/Contents/Home")
    if not java_home and mac.is_dir():
        java_home = str(mac)
    if java_home:
        env["JAVA_HOME"] = java_home
        env["PATH"] = str(Path(java_home) / "bin") + os.pathsep + env.get("PATH", "")
    if (WORK / "tools/svn").is_file():
        env["PATH"] = str(WORK / "tools") + os.pathsep + env["PATH"]
    return env


def d4j(args: list[str], cwd: Path, timeout: int = 900):
    return run([str(tool_path("defects4j"))] + args, cwd=cwd, env=d4j_env(), timeout=timeout)


def export(workspace: Path, name: str) -> str:
    proc = d4j(["export", "-p", name], workspace)
    if proc.returncode:
        raise RuntimeError("defects4j export " + name + ": " + proc.stderr[-1500:])
    return proc.stdout.strip()


@dataclass
class Checkout:
    bug_id: str
    workspace: Path
    source_root: Path
    test_root: Path
    classes: Path
    test_classes: Path
    classpath: list[str]
    triggers: list[str]
    java: str
    failures: dict[str, str] = field(default_factory=dict)   # trigger -> stack trace

    @property
    def roots(self) -> list[str]:
        return [str(self.source_root), str(self.test_root)]


def checkout(bug_id: str, workspace: Path) -> Checkout:
    """Check out and compile the buggy version (if not already present)."""
    project, number = bug_id.rsplit("-", 1)
    if not (workspace / ".defects4j.config").exists():
        workspace.parent.mkdir(parents=True, exist_ok=True)
        proc = d4j(["checkout", "-p", project, "-v", number + "b", "-w", str(workspace)], workspace.parent)
        if proc.returncode:
            raise RuntimeError("checkout failed: " + proc.stderr[-1500:])
    proc = d4j(["compile"], workspace)
    if proc.returncode:
        raise RuntimeError("compile failed: " + proc.stderr[-3000:])
    resolve = lambda p: (Path(p) if Path(p).is_absolute() else workspace / p).resolve()
    classpath = [str(resolve(p)) for p in export(workspace, "cp.test").split(os.pathsep) if p]
    classes, test_classes = resolve(export(workspace, "dir.bin.classes")), resolve(export(workspace, "dir.bin.tests"))
    classpath = list(dict.fromkeys([str(classes), str(test_classes)] + classpath))
    env = d4j_env()
    java = str(Path(env["JAVA_HOME"]) / "bin/java") if env.get("JAVA_HOME") else "java"
    return Checkout(bug_id, workspace.resolve(), resolve(export(workspace, "dir.src.classes")), resolve(export(workspace, "dir.src.tests")),
                    classes, test_classes, classpath, [t for t in export(workspace, "tests.trigger").splitlines() if t], java)


def covered_lines(xml_path: Path) -> dict[str, list[int]]:
    """Executed source lines per binary class name (e.g. a/b/C$D)."""
    result: dict[str, list[int]] = {}
    root = ET.parse(xml_path).getroot()
    for package in root.iter("package"):
        files = {}
        for source in package.findall("sourcefile"):
            files[source.attrib["name"]] = sorted(int(l.attrib["nr"]) for l in source.findall("line") if int(l.attrib.get("ci", 0)) > 0)
        for cls in package.findall("class"):
            lines = files.get(cls.attrib.get("sourcefilename", ""), [])
            if lines:
                result[cls.attrib["name"].replace("/", ".")] = lines
    return result


def covered_methods(xml_path: Path) -> list[str]:
    """Bytecode signatures of methods with at least one executed instruction."""
    result = []
    for cls in ET.parse(xml_path).getroot().iter("class"):
        owner = cls.attrib["name"].replace("/", ".")
        for method in cls.findall("method"):
            counter = next((c for c in method.findall("counter") if c.attrib["type"] == "INSTRUCTION"), None)
            if counter is not None and int(counter.attrib["covered"]) > 0:
                result.append(owner + "." + method.attrib["name"] + method.attrib["desc"])
    return sorted(set(result))


def run_trigger(co: Checkout, trigger: str, output: Path) -> dict:
    """Run one failing test under JaCoCo; return coverage and its stack trace."""
    output.mkdir(parents=True, exist_ok=True)
    execution, xml = output / "coverage.exec", output / "coverage.xml"
    env = d4j_env()
    env["JAVA_TOOL_OPTIONS"] = (env.get("JAVA_TOOL_OPTIONS", "") + " -javaagent:" + str(tool_path("jacoco_agent"))
                                + "=destfile=" + str(execution.resolve()) + ",append=false").strip()
    (co.workspace / "failing_tests").unlink(missing_ok=True)
    proc = run([str(tool_path("defects4j")), "test", "-t", trigger], cwd=co.workspace, env=env, timeout=900)
    (output / "test-stdout.txt").write_text(proc.stdout + proc.stderr)
    failing = co.workspace / "failing_tests"
    trace = failing.read_text(errors="replace") if failing.exists() else ""
    result = {"trigger": trigger, "stacktrace": trace, "coverage": [], "lines": {}, "coverage_status": "UNKNOWN"}
    if not execution.exists():
        result["coverage_reason"] = "coverage file missing"
        return result
    # Only real class files: test resource directories can hold malformed
    # archives that make the JaCoCo report fail.
    report = ["java", "-jar", str(tool_path("jacoco_cli")), "report", str(execution), "--xml", str(xml)]
    for i, directory in enumerate((co.classes, co.test_classes)):
        staged = output / "classes" / str(i)
        for original in Path(directory).rglob("*.class"):
            copy = staged / original.relative_to(directory)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, copy)
        report += ["--classfiles", str(staged)]
    proc = run(report, cwd=output, env=d4j_env(), timeout=300)
    shutil.rmtree(output / "classes", ignore_errors=True)
    if proc.returncode:
        result["coverage_reason"] = proc.stderr[-1000:]
        return result
    result.update(coverage=covered_methods(xml), lines=covered_lines(xml), coverage_status="PASS")
    return result


def stack_frames(trace: str) -> list[tuple[str, str, str, int]]:
    """Frames of the deepest cause first (Java prints wrappers before causes)."""
    frames = []
    for section in reversed(re.split(r"(?m)^Caused by:\s*", trace)):
        frames.extend((o, n, f, int(l)) for o, n, f, l in FRAME.findall(section))
    return frames
