"""One final evaluator for patches from either backend, using original tests."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import subprocess
import uuid

from ..adapters.defects4j import command,export
from ..pipeline import save


def evaluate_patch(project,bug,patch: str,output: Path,timeout=1800):
    directory=output/(f'{project}-{bug}-'+uuid.uuid4().hex[:12])
    directory.mkdir(parents=True,exist_ok=False)
    workspace=directory/'checkout'
    patchfile=directory/'candidate.patch';patchfile.write_text(patch)
    result={'bug_id':f'{project}-{bug}','patch_hash':hashlib.sha256(patch.encode()).hexdigest(),
            'patch_file':str(patchfile),'artifact_dir':str(directory),'status':'UNKNOWN',
            'plausible':False,'correctness':'uncertain','test_scope':'all original trigger tests and full original suite'}
    def record(name,proc):
        (directory/(name+'-stdout.txt')).write_text(proc.stdout)
        (directory/(name+'-stderr.txt')).write_text(proc.stderr)
        return proc.returncode==0
    def test_pass(proc):return proc.returncode==0 and bool(re.search(r'Failing tests:\s*0\b',proc.stdout))
    try:
        if not record('checkout',command(['checkout','-p',project,'-v',str(bug)+'b','-w',str(workspace)],directory,timeout)):
            result['status']='CHECKOUT_FAILED'
        else:
            source=Path(export(workspace,'dir.src.classes'))
            source=(source if source.is_absolute() else workspace/source).resolve()
            if not source.is_relative_to(workspace.resolve()):raise ValueError('Exported production directory escapes checkout')
            stats=subprocess.run(['git','apply','--numstat',str(patchfile.resolve())],cwd=workspace,capture_output=True,text=True,timeout=30)
            files=[line.split('\t',2)[-1] for line in stats.stdout.splitlines()]
            if stats.returncode or not files:raise ValueError('Invalid or empty unified patch')
            for file in files:
                path=Path(file)
                target=(workspace/path).resolve()
                if path.is_absolute() or '..' in path.parts or not target.is_relative_to(source) or path.suffix!='.java':
                    raise ValueError('Patch must modify Java production sources only: '+file)
            applied=subprocess.run(['git','apply','--check',str(patchfile.resolve())],cwd=workspace,capture_output=True,text=True,timeout=30)
            if not record('apply-check',applied):result['status']='PATCH_APPLY_FAILED'
            else:
                applied=subprocess.run(['git','apply',str(patchfile.resolve())],cwd=workspace,capture_output=True,text=True,timeout=30)
                if not record('apply',applied):result['status']='PATCH_APPLY_FAILED'
                elif not record('compile',command(['compile'],workspace,timeout)):result['status']='COMPILE_FAILED'
                else:
                    triggers=export(workspace,'tests.trigger').splitlines();passed=True
                    for i,trigger in enumerate(triggers):
                        proc=command(['test','-t',trigger],workspace,timeout);record('trigger-'+str(i),proc)
                        if not test_pass(proc):passed=False;break
                    result['trigger_tests']=triggers;result['trigger_status']='PASS' if passed and triggers else 'FAIL'
                    if not passed or not triggers:result['status']='TRIGGER_FAILED'
                    else:
                        proc=command(['test'],workspace,timeout);record('full-suite',proc)
                        result['full_suite_status']='PASS' if test_pass(proc) else 'FAIL'
                        result['plausible']=test_pass(proc)
                        result['status']='PLAUSIBLE' if result['plausible'] else 'FULL_SUITE_FAILED'
    except subprocess.TimeoutExpired:result['status']='TIMEOUT'
    except (OSError,ValueError,RuntimeError) as exc:result.update(status='EVALUATION_ERROR',error=str(exc))
    save(directory/'evaluation.json',result)
    return result
