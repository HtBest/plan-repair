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
# Java 9+ frames can carry a class loader / module prefix: "at app//a.B.m(...)", "at mod@1.0/a.B.m(...)".
MODULE_PREFIX = re.compile(r"(\bat\s+)(?:[\w.$@+-]*/)+(?=[\w$]+\.)")


def plain_frames(trace: str) -> str:
    """The trace with module / class loader prefixes removed from its frames."""
    return MODULE_PREFIX.sub(r"\1", trace)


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


# Defects4J commands; SPECREPAIR_D4J_TIMEOUT (seconds) for slow file systems (e.g. SVN checkouts of Chart).
D4J_TIMEOUT = int(os.environ.get("SPECREPAIR_D4J_TIMEOUT", "900"))
# Running one failing test with coverage, and the JaCoCo report (long on a loaded shared file system).
TEST_TIMEOUT = int(os.environ.get("SPECREPAIR_D4J_TEST_TIMEOUT", "2700"))
COVERAGE_TIMEOUT = int(os.environ.get("SPECREPAIR_COVERAGE_TIMEOUT", "1800"))


def d4j(args: list[str], cwd: Path, timeout: int = D4J_TIMEOUT):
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
    # Multi-module projects (SWE-bench-Live): every source / test root and class directory; empty = the single ones above.
    source_roots: list[Path] = field(default_factory=list)
    test_roots: list[Path] = field(default_factory=list)
    class_dirs: list[Path] = field(default_factory=list)
    test_class_dirs: list[Path] = field(default_factory=list)

    @property
    def roots(self) -> list[str]:
        return list(dict.fromkeys([str(r) for r in (self.source_roots or [self.source_root])]
                                  + [str(r) for r in (self.test_roots or [self.test_root])]))

    @property
    def test_prefixes(self) -> tuple[str, ...]:
        """Test source roots, for `str(file).startswith(co.test_prefixes)`."""
        return tuple(str(r) for r in (self.test_roots or [self.test_root]))

    @property
    def all_class_dirs(self) -> list[Path]:
        return list(dict.fromkeys((self.class_dirs or [self.classes]) + (self.test_class_dirs or [self.test_classes])))


def swel(bug_id: str) -> bool:
    """SWE-bench-Live bugs behind the Defects4J-compatible shim (repair_agent/swebench_live/bin/defects4j)."""
    return bug_id.startswith("Swel")


def platform_jars(classpath: list[str]) -> list[str]:
    """What running Jupiter tests on the JUnit Platform needs beyond a test classpath that has the Jupiter API: the Jupiter
    engine, the platform engine, commons and launcher of the matching versions, from the same local Maven repository
    (surefire adds them itself, so its recorded classpath may lack them). [] when the tests are not Jupiter tests or a
    jar is missing."""
    names = {os.path.basename(p): p for p in classpath}
    api = next((p for n, p in names.items() if re.match(r"junit-jupiter-api-.+\.jar$", n) and "/org/junit/" in p), None)
    if api is None:
        return []
    repo = Path(api.split("/org/junit/")[0])
    jupiter = re.match(r"junit-jupiter-api-(.+)\.jar$", os.path.basename(api)).group(1)
    major, _, rest = jupiter.partition(".")
    platform = next((re.match(r"junit-platform-[a-z]+-(.+)\.jar$", n).group(1) for n in names
                     if re.match(r"junit-platform-(engine|commons)-.+\.jar$", n)),
                    jupiter if int(major) >= 6 else "1." + rest)      # JUnit 5.x.y pairs with Platform 1.x.y; 6 shares one version
    wanted = [("org/junit/jupiter", "junit-jupiter-engine", jupiter)] + [("org/junit/platform", a, platform) for a in
                                                                         ("junit-platform-engine", "junit-platform-commons", "junit-platform-launcher")]
    found = []
    for group, artifact, version in wanted:
        if any(n.startswith(artifact + "-") for n in names):
            continue
        jar = repo / group / artifact / version / (artifact + "-" + version + ".jar")
        if not jar.is_file():
            return []
        found.append(str(jar))
    return found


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
    co = Checkout(bug_id, workspace.resolve(), resolve(export(workspace, "dir.src.classes")), resolve(export(workspace, "dir.src.tests")),
                  classes, test_classes, classpath, [t for t in export(workspace, "tests.trigger").splitlines() if t], java)
    if swel(bug_id):
        # The bug's own JDK; every module the failing tests' classpath reaches (derived from the tests, not the fix).
        co.java = str(Path(export(workspace, "swel.java.home")) / "bin/java")
        dirs = lambda name: [resolve(p) for p in export(workspace, name).split(os.pathsep) if p]
        co.source_roots, co.test_roots = dirs("swel.src.dirs"), dirs("swel.test.dirs")
        co.class_dirs, co.test_class_dirs = dirs("swel.bin.dirs"), dirs("swel.bintest.dirs")
        co.classpath.extend(j for j in platform_jars(co.classpath) if j not in co.classpath)
    return co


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
    # Behind the SWE-bench-Live shim Maven runs the test in a forked JVM, and the Maven JVM (which gets the agent too)
    # exits last: append, so it does not overwrite the test JVM's data with its own empty data.
    execution.unlink(missing_ok=True)
    env["JAVA_TOOL_OPTIONS"] = (env.get("JAVA_TOOL_OPTIONS", "") + " -javaagent:" + str(tool_path("jacoco_agent"))
                                + "=destfile=" + str(execution.resolve()) + ",append=" + ("true" if swel(co.bug_id) else "false")).strip()
    calls = output / "runtime-calls"
    recorder = tool_path("call_recorder")
    record_calls = os.environ.get("SPECREPAIR_RUNTIME_CALLS", "1") != "0" and recorder.is_file()
    if record_calls:
        # After JaCoCo, so JaCoCo instruments (and identifies) the original class files.
        shutil.rmtree(calls, ignore_errors=True)
        calls.mkdir(parents=True)
        (output / "project-classes.txt").write_text("\n".join(project_classes(co)) + "\n")
        env["JAVA_TOOL_OPTIONS"] += (" -javaagent:" + str(recorder) + "=classes=" + str((output / "project-classes.txt").resolve())
                                     + ";out=" + str(calls.resolve()))
    (co.workspace / "failing_tests").unlink(missing_ok=True)
    proc = run([str(tool_path("defects4j")), "test", "-t", trigger], cwd=co.workspace, env=env, timeout=TEST_TIMEOUT)
    (output / "test-stdout.txt").write_text(proc.stdout + proc.stderr)
    failing = co.workspace / "failing_tests"
    trace = plain_frames(failing.read_text(errors="replace")) if failing.exists() else ""
    result = {"trigger": trigger, "stacktrace": trace, "coverage": [], "lines": {}, "coverage_status": "UNKNOWN",
              "runtime_calls": runtime_calls(calls) if record_calls else [],
              "runtime_calls_status": "RECORDED" if record_calls else ("DISABLED" if recorder.is_file() else "NO_RECORDER_JAR")}
    if not execution.exists():
        result["coverage_reason"] = "coverage file missing"
        return result
    # Only real class files: test resource directories can hold malformed
    # archives that make the JaCoCo report fail.
    report = ["java", "-jar", str(tool_path("jacoco_cli")), "report", str(execution), "--xml", str(xml)]
    for i, directory in enumerate(co.all_class_dirs):
        staged = output / "classes" / str(i)
        for original in Path(directory).rglob("*.class"):
            copy = staged / original.relative_to(directory)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, copy)
        report += ["--classfiles", str(staged)]
    proc = run(report, cwd=output, env=d4j_env(), timeout=COVERAGE_TIMEOUT)
    shutil.rmtree(output / "classes", ignore_errors=True)
    if proc.returncode:
        result["coverage_reason"] = proc.stderr[-1000:]
        return result
    result.update(coverage=covered_methods(xml), lines=covered_lines(xml), coverage_status="PASS")
    return result


def project_classes(co: Checkout) -> list[str]:
    """Binary names of the compiled project and test classes (what the call recorder instruments)."""
    names = set()
    for directory in co.all_class_dirs:
        for path in Path(directory).rglob("*.class"):
            names.add(str(path.relative_to(directory).with_suffix("")).replace(os.sep, ".").replace("/", "."))
    return sorted(names)


def runtime_calls(directory: Path) -> list[dict]:
    """Caller -> callee edges recorded while the test ran (one file per JVM)."""
    edges = {}
    for path in sorted(directory.glob("calls-*.tsv")):
        for line in path.read_text(errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) != 6 or not parts[4].lstrip("-").isdigit():
                continue
            callee, owner, name, file, number, via = parts
            edge = {"callee": callee, "caller_owner": owner, "caller_name": name, "caller_file": file, "caller_line": int(number), "via": via}
            edges[tuple(edge.values())] = edge
    return list(edges.values())


def stack_frames(trace: str) -> list[tuple[str, str, str, int]]:
    """Frames of the deepest cause first (Java prints wrappers before causes)."""
    frames = []
    for section in reversed(re.split(r"(?m)^Caused by:\s*", trace)):
        frames.extend((o, n, f, int(l)) for o, n, f, l in FRAME.findall(section))
    return frames
