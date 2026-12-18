"""Small shared helpers: bounded subprocesses, tool locations, JSON output."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import signal
import subprocess
import uuid
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT.parent / "tmp"   # caches, checkouts and tools live outside the Git tree
# Sources are read and written byte for byte (latin-1); javac decodes them with this encoding (UTF-8 for projects whose
# sources are UTF-8 with non-ASCII literals, e.g. the SWE-bench-Live ones).
JAVAC_ENCODING = os.environ.get("SPECREPAIR_JAVAC_ENCODING", "ISO-8859-1")


def tool_path(name: str) -> Path:
    defaults = {
        "analysis_jar": ROOT / "java-analysis/target/java-analysis-0.1.0.jar",
        "wala_exclusions": ROOT / "java-analysis/src/main/resources/library-exclusions.txt",
        "call_recorder": ROOT / "java-agent/target/call-recorder-0.1.0.jar",
        "jacoco_agent": WORK / "tools/jacoco-agent.jar",
        "jacoco_cli": WORK / "tools/jacoco-cli.jar",
        "defects4j": WORK / "defects4j/framework/bin/defects4j",
    }
    return Path(os.environ.get("SPECREPAIR_" + name.upper(), str(defaults[name]))).resolve()


def run(argv: list[str], *, cwd: Path, env: dict | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    """Run with a timeout; on timeout kill the whole process group."""
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def save(path: Path, value: Any):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + "." + uuid.uuid4().hex + ".pending")
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")
    pending.replace(path)


def java_major(java: str) -> int:
    """Feature release of the JDK that `java` belongs to (from its `release` file); 0 if unknown."""
    release = Path(java).resolve().parents[1] / "release"
    try:
        match = re.search(r'JAVA_VERSION="(?:1\.)?(\d+)', release.read_text())
        return int(match.group(1)) if match else 0
    except OSError:
        return 0


def analysis_java(java: str) -> str:
    """The JVM for the WALA bridge: the project's, unless its class library is newer than WALA reads (Java 22+); then
    SPECREPAIR_ANALYSIS_JAVA (a JDK 21) when set."""
    newer = os.environ.get("SPECREPAIR_ANALYSIS_JAVA")
    return newer if newer and java_major(java) > 21 else java


def wala_classpath(classpath: str, directory: Path) -> str:
    """WALA follows manifest Class-Path entries and fails on missing ones: jars naming a missing file are replaced by a
    copy without Class-Path (the test classpath already lists the jars that exist). Other entries are unchanged."""
    import zipfile
    entries = []
    for entry in classpath.split(os.pathsep):
        if entry.endswith(".jar") and os.path.isfile(entry):
            try:
                with zipfile.ZipFile(entry) as jar:
                    manifest = jar.read("META-INF/MANIFEST.MF").decode("utf-8", "replace") if "META-INF/MANIFEST.MF" in jar.namelist() else ""
                    listed = re.search(r"^Class-Path:(.*(?:\r?\n .*)*)", manifest, re.M)
                    names = re.sub(r"\r?\n ", "", listed.group(1)).split() if listed else []
                    if any(not (Path(entry).parent / n).exists() for n in names if "://" not in n):
                        copy = directory / "jars" / (uuid.uuid5(uuid.NAMESPACE_URL, entry).hex + ".jar")
                        if not copy.exists():
                            copy.parent.mkdir(parents=True, exist_ok=True)
                            cleaned = re.sub(r"^Class-Path:.*(?:\r?\n .*)*\r?\n", "", manifest, flags=re.M)
                            with zipfile.ZipFile(copy, "w") as out:
                                for item in jar.infolist():
                                    out.writestr(item, cleaned if item.filename == "META-INF/MANIFEST.MF" else jar.read(item))
                        entry = str(copy)
            except (zipfile.BadZipFile, OSError):
                pass
        entries.append(entry)
    return os.pathsep.join(entries)


WALA_MAJOR = 65   # Java 21 class files: the newest the WALA bridge reads


def downgraded_classes(classpath: str, directory: Path) -> str:
    """Class directories of a project compiled for Java 22+, copied with the class file version set to Java 21's, for
    WALA only (Java 22-26 added no bytecode instructions, so the content reads the same). Jars are unchanged."""
    entries = []
    for i, entry in enumerate(classpath.split(os.pathsep)):
        if os.path.isdir(entry):
            target = directory / "classes" / str(i)
            for path in Path(entry).rglob("*.class"):
                data = bytearray(path.read_bytes())
                if data[:4] == b"\xca\xfe\xba\xbe" and int.from_bytes(data[6:8], "big") > WALA_MAJOR:
                    data[4:8] = (0).to_bytes(2, "big") + WALA_MAJOR.to_bytes(2, "big")
                copy = target / path.relative_to(entry)
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(bytes(data))
            entry = str(target)
        entries.append(entry)
    return os.pathsep.join(entries)


def java_analysis(request: dict, directory: Path, java: str = "java", timeout: int = 600) -> dict:
    """Run the WALA bridge; keep input, output and logs under `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    newer = analysis_java(java) != java
    java = analysis_java(java)
    if request.get("classpath"):
        classpath = wala_classpath(request["classpath"], directory)
        request = dict(request, classpath=downgraded_classes(classpath, directory) if newer else classpath)
    request_path, output_path = directory / "analysis-request.json", directory / "analysis-output.json"
    save(request_path, request)
    argv = [java, os.environ.get("SPECREPAIR_HEAP", "-Xmx6g"), "-jar", str(tool_path("analysis_jar")), str(request_path), str(output_path)]
    try:
        proc = run(argv, cwd=directory, timeout=timeout)
    except subprocess.TimeoutExpired:
        # A busy node can slow the analysis down a lot: once more with three times the time.
        proc = run(argv, cwd=directory, timeout=3 * timeout)
    (directory / "analysis-stderr.txt").write_text(proc.stderr)
    if proc.returncode:
        # The exception message line, not the trailing stack frame.
        lines = proc.stderr.strip().splitlines()
        message = next((l for l in lines if "Exception" in l and not l.lstrip().startswith("at ")), lines[-1] if lines else "analysis failed")
        raise RuntimeError(message)
    return json.loads(output_path.read_text())
