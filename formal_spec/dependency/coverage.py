from __future__ import annotations

from pathlib import Path
import os
import subprocess
import xml.etree.ElementTree as ET
import shutil

from ..tools import tool_path
from ..process import run_process


def covered_methods(xml_path: Path) -> list[str]:
    result = []
    for cls in ET.parse(xml_path).getroot().iter('class'):
        owner = cls.attrib['name'].replace('/', '.')
        for method in cls.findall('method'):
            counter = next((c for c in method.findall('counter') if c.attrib['type'] == 'INSTRUCTION'), None)
            if counter is not None and int(counter.attrib['covered']) > 0:
                result.append(owner + '.' + method.attrib['name'] + method.attrib['desc'])
    return sorted(set(result))


def collect_coverage(command: list[str], cwd: Path, classfiles: list[str], output: Path, timeout: int = 300, env: dict | None = None) -> tuple[list[str], dict]:
    """Instrument a single run and retain coverage even when its test fails."""
    output.mkdir(parents=True, exist_ok=False)
    execution = output / 'coverage.exec'
    xml = output / 'coverage.xml'
    env = dict(os.environ if env is None else env)
    option = '-javaagent:' + str(tool_path('jacoco_agent')) + '=destfile=' + str(execution.resolve()) + ',append=false'
    env['JAVA_TOOL_OPTIONS'] = (env.get('JAVA_TOOL_OPTIONS', '') + ' ' + option).strip()
    try:
        proc = run_process(command,cwd=cwd,env=env,timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], {"status": "UNKNOWN", "reason": "Test timeout", "command": command}
    (output/'stdout.txt').write_text(proc.stdout)
    (output/'stderr.txt').write_text(proc.stderr)
    if not execution.exists():
        return [], {"status": "UNKNOWN", "reason": "Coverage file missing", "returncode": proc.returncode}
    report = ['java','-jar',str(tool_path('jacoco_cli')),'report',str(execution),'--xml',str(xml)]
    # Test-output directories also contain deliberately malformed archive
    # fixtures. JaCoCo recursively opens ZIP/JAR resources when given the whole
    # directory, which can fail before it reports any Java coverage. Stage only
    # real class files, preserving relative names and the original binaries.
    staging=output/'report-classes'
    for i,directory in enumerate(classfiles):
        path=Path(directory)
        if path.is_dir():
            destination=staging/str(i);destination.mkdir(parents=True,exist_ok=True)
            for original in path.rglob('*.class'):
                copied=destination/original.relative_to(path)
                copied.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(original,copied)
            report += ['--classfiles',str(destination)]
        elif path.suffix=='.class':report += ['--classfiles',str(path)]
        else:return [], {'status':'UNKNOWN','reason':'Coverage requires class files/directories: '+str(path)}
    result = subprocess.run(report,capture_output=True,text=True,timeout=120)
    if result.returncode: return [], {"status":"UNKNOWN","reason":result.stderr}
    return covered_methods(xml), {"status":"PASS","returncode":proc.returncode,"command":command,"xml":str(xml)}
