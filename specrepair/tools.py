"""Small shared helpers: bounded subprocesses, tool locations, JSON output."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import uuid
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT.parent / "tmp"   # caches, checkouts and tools live outside the Git tree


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


def java_analysis(request: dict, directory: Path, java: str = "java", timeout: int = 600) -> dict:
    """Run the WALA bridge; keep input, output and logs under `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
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
