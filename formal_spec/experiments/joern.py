"""Isolated Joern service and CPG preparation, without model requests."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import time

from ..tools import tool_path
from ..process import run_process


def joern_java_home():
    configured=os.environ.get('FORMAL_SPEC_JOERN_JAVA_HOME')
    if configured:return configured
    mac_home=Path('/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home')
    if (mac_home/'lib/modules').is_file():return str(mac_home)
    proc=subprocess.run(['java','-XshowSettings:properties','-version'],capture_output=True,text=True,timeout=20)
    match=re.search(r'java.home\s*=\s*(.+)',proc.stderr)
    if not match:raise ValueError('Set FORMAL_SPEC_JOERN_JAVA_HOME to a complete JDK >= 17')
    return match.group(1).strip()


@contextmanager
def service(source: Path,project: str,directory: Path,python: str,env: dict):
    directory.mkdir(parents=True,exist_ok=False)
    server_env=dict(env);server_env['JAVA_HOME']=joern_java_home()
    server_env['PATH']=str(tool_path('joern').parents[2])+os.pathsep+server_env.get('PATH','')
    cpg=directory/'cpg.bin'
    proc=run_process([str(tool_path('joern').with_name('javasrc2cpg')),'--enable-file-content',str(source),'-o',str(cpg)],cwd=directory,env=server_env,timeout=300)
    (directory/'cpg-generation.txt').write_text(proc.stdout+proc.stderr)
    if proc.returncode:raise RuntimeError('Java CPG generation failed')
    with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    address='127.0.0.1:'+str(port)
    with (directory/'server.txt').open('w') as log:
        process=subprocess.Popen([str(tool_path('joern')),'--server','--server-host','127.0.0.1','--server-port',str(port)],cwd=directory,env=server_env,stdout=log,stderr=log,start_new_session=True)
        try:
            deadline=time.monotonic()+90
            while time.monotonic()<deadline:
                if process.poll() is not None:raise RuntimeError('Joern server stopped during startup')
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=1):break
                except OSError:time.sleep(.2)
            else:raise TimeoutError('Joern startup timeout')
            query='importCpg(inputPath='+json.dumps(str(cpg))+', projectName='+json.dumps(project)+')'
            script='import json; from cpgqls_client import CPGQLSClient; r=CPGQLSClient('+repr(address)+').execute('+repr(query)+'); print(json.dumps(r)); raise SystemExit(0 if r.get("success") else 1)'
            imported=run_process([python,'-c',script],cwd=directory,env=server_env,timeout=180)
            (directory/'import-result.txt').write_text(imported.stdout+imported.stderr)
            if imported.returncode:raise RuntimeError('Joern CPG import failed')
            yield address
        finally:
            try:os.killpg(process.pid,signal.SIGTERM)
            except ProcessLookupError:pass
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL);process.wait()
