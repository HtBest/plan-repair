from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import uuid
from typing import Any
from .process import run_process


ROOT = Path(__file__).resolve().parents[1]


def tool_path(name: str) -> Path:
    defaults = {
        "analysis_jar": ROOT / "java-analysis/target/java-analysis-0.1.0.jar",
        "openjml": ROOT.parent / "tmp/tools/openjml/openjml",
        "jacoco_agent": ROOT.parent / "tmp/tools/jacoco-agent.jar",
        "jacoco_cli": ROOT.parent / "tmp/tools/jacoco-cli.jar",
        "defects4j": ROOT.parent / "tmp/defects4j/framework/bin/defects4j",
        "joern": ROOT.parent / "tmp/tools/joern/joern-cli/joern",
        "wala_exclusions": ROOT / "java-analysis/src/main/resources/library-exclusions.txt",
    }
    return Path(os.environ.get("FORMAL_SPEC_" + name.upper(), str(defaults[name]))).resolve()


def java_analysis(request: dict[str, Any], directory: Path, timeout: int = 180) -> dict[str, Any]:
    directory=directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    tmp=directory/('java-analysis-'+uuid.uuid4().hex)
    tmp.mkdir()
    try:
        input_path, output_path = tmp/'input.json', tmp/'output.json'
        input_path.write_text(json.dumps(request))
        proc = run_process([os.environ.get("FORMAL_SPEC_JAVA") or request.get('java') or 'java', os.environ.get('FORMAL_SPEC_HEAP','-Xmx4g'), "-jar", str(tool_path("analysis_jar")),str(input_path),str(output_path)],cwd=directory,timeout=timeout)
        (tmp/'stdout.txt').write_text(proc.stdout)
        (tmp/'stderr.txt').write_text(proc.stderr)
        (tmp/'resources.json').write_text(json.dumps({'elapsed_seconds':proc.elapsed_seconds,'peak_tree_rss_kib_sampled':proc.peak_tree_rss_kib_sampled,'rss_sampling_seconds':proc.rss_sampling_seconds,'exit_code':proc.returncode}))
        if proc.returncode:
            raise RuntimeError(proc.stderr[-6000:])
        return json.loads(output_path.read_text())
    except subprocess.TimeoutExpired as exc:
        for name,data in (('stdout',exc.stdout),('stderr',exc.stderr)):
            (tmp/(name+'.txt')).write_text(data.decode(errors='replace') if isinstance(data,bytes) else data or '')
        (tmp/'resources.json').write_text(json.dumps({'timeout_seconds':timeout,'peak_tree_rss_kib_sampled':getattr(exc,'peak_tree_rss_kib_sampled',None),'exit_code':'TIMEOUT'}))
        raise RuntimeError(f'Java analysis timed out after {timeout}s; diagnostics: {tmp}') from exc
