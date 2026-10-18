"""Launch existing backends from an isolated copy of the current source tree."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from contextlib import ExitStack

from ..tools import ROOT,tool_path
from ..adapters.defects4j import d4j_env,command as d4j_command,export
from ..pipeline import save
from .evaluator import evaluate_patch
from .patches import replacement_diff


def isolated_source(destination: Path):
    if destination.exists():raise FileExistsError(destination)
    # Keep script/config sources, excluding historical runs and runtime directories.
    def ignore(directory,names):
        excluded={'.git','.venv','.venv-backends','.venv-reinfix','runs','__pycache__','.pytest_cache','target','node_modules','defects4j','auto_gpt_workspace','output','spec_logs'}
        if Path(directory)==ROOT/'data':
            # Historical patch corpora (~120 MB) are never read by either backend.
            excluded.update(('derivated_patches','root_patches'))
        if Path(directory).name=='experimental_setups':
            excluded.update(n for n in names if n.startswith('experiment_') or n in ('experiments_list.txt',))
        excluded.update(n for n in names if n=='.env' or n.startswith('.env.') or n.endswith(('.key','.pem','.secret')) or n in ('credentials.json','token.txt','.claude','.runtime'))
        return set(names)&excluded
    shutil.copytree(ROOT,destination,ignore=ignore)
    for relative in ('repair_agent','ReInFix'):
        assets=destination/relative/'defects4j';assets.mkdir()
        shared=tool_path('defects4j').parents[2]
        for name in ('framework','major','project_repos','buggy-lines','buggy-methods'):
            (assets/name).symlink_to(shared/name,target_is_directory=True)
        exp=destination/relative/'experimental_setups'
        exp.mkdir(exist_ok=True)
        (exp/'experiments_list.txt').write_text('')


def main(argv=None):
    p=argparse.ArgumentParser()
    p.add_argument('--backend',choices=('repairagent','reinfix'),required=True)
    p.add_argument('--bug',required=True);p.add_argument('--variant',choices=('sf','mf'),default='sf')
    p.add_argument('--model',required=True);p.add_argument('--condition',required=True)
    p.add_argument('--run-dir',type=Path,required=True);p.add_argument('--result-file',type=Path,required=True)
    p.add_argument('--python')
    a=p.parse_args(argv)
    a.python=a.python or os.environ.get('FORMAL_SPEC_BACKEND_PYTHON') or str(ROOT/('.venv-backends' if a.backend=='repairagent' else '.venv-reinfix')/'bin/python')
    if not Path(a.python).is_file():raise FileNotFoundError('Backend Python environment is not installed: '+a.python)
    directory=a.run_dir.resolve();checkout=directory/'source';isolated_source(checkout)
    from .freeze import source_snapshot
    expected=os.environ.get('FORMAL_SPEC_SOURCE_DIGEST')
    if expected and source_snapshot(checkout)['sha256']!=expected:raise ValueError('Launch source differs from recorded source snapshot')
    env=d4j_env();env['PYTHONPATH']=str(checkout)+os.pathsep+env.get('PYTHONPATH','')
    env['PATH']=str(tool_path('defects4j').parent)+os.pathsep+env.get('PATH','')
    env['FORMAL_SPEC_MODE']=a.condition
    env['FORMAL_SPEC_BACKEND']=a.backend
    env['REINFIX_VALIDATION_ROOT']=str(directory/'backend-validation')
    for name in ('analysis_jar','openjml','jacoco_agent','jacoco_cli','defects4j','wala_exclusions','joern'):env['FORMAL_SPEC_'+name.upper()]=str(tool_path(name))
    env['FORMAL_SPEC_OUTPUT']=str(directory/'spec')
    project,number=a.bug.rsplit('-',1)
    if a.backend=='repairagent':
        cwd=checkout/'repair_agent'
        cycles=int(env.get('FORMAL_SPEC_MAX_CYCLES','40'))
        if not 1<=cycles<=40:raise ValueError('Invalid RepairAgent cycle limit')
        command=[a.python,str(cwd/'repairagent.py'),'run','--bugs',project+' '+number,'--model',a.model,'--max-cycles',str(cycles),'--hyperparams',str(cwd/'hyperparams.json')]
    else:
        cwd=checkout/'ReInFix';bugfile=directory/'bug.txt';bugfile.write_text(a.bug+'\n')
        script=cwd/'src'/('reinfix_mf_pipeline.py' if a.variant=='mf' else 'reinfix_pipeline.py')
        command=[a.python,str(script),str(bugfile),str(cwd/'hyperparams.json'),a.model,'--mode','baseline' if a.condition=='baseline' else 'spec']
    with ExitStack() as stack:
        if a.backend=='reinfix':
            from .joern import service as joern_service
            from .rag import service as rag_service
            # Validate required retrieval inputs before any model request.
            corpus=env.get('REINFIX_RAG_CORPUS')
            if not corpus or not Path(corpus).is_file():raise ValueError('Original ReInFix retrieval corpus is missing; set REINFIX_RAG_CORPUS')
            workspace=cwd/('defects4j/'+a.bug+'_buggy' if a.condition=='baseline' else 'auto_gpt_workspace/'+project.lower()+'_'+number+'_buggy')
            workspace.parent.mkdir(parents=True,exist_ok=True)
            prepared=d4j_command(['checkout','-p',project,'-v',number+'b','-w',str(workspace)],workspace.parent)
            (directory/'checkout.txt').write_text(prepared.stdout+prepared.stderr)
            if prepared.returncode:raise RuntimeError('ReInFix checkout failed')
            env['JOERN_ADDR']=stack.enter_context(joern_service(workspace,a.bug+'_buggy',directory/'joern',a.python,env))
            env['REINFIX_RAG_URL']=stack.enter_context(rag_service(cwd,a.python,env,directory))
        proc=subprocess.run(command,cwd=cwd,env=env)
    records=[]
    for path in cwd.glob('experimental_setups/experiment_*/bug_results.jsonl'):
        records.extend(json.loads(line) for line in path.read_text().splitlines() if line.strip())
    candidates=[]
    if a.backend=='repairagent':
        candidates=[p.read_text() for p in sorted((directory/'native-plausible').glob('*.patch'))]
    else:
        dataset=json.loads((cwd/'D4J_dataset'/('defects4j-'+a.variant+'.json')).read_text())
        # Preserve the backend's native validation order and first-plausible stop.
        paths=sorted(cwd.glob('experimental_setups/experiment_*/plausible_patches/plausible_patches_'+a.bug.replace('-','_')+'.json'))
        for path in paths:
            for item in json.loads(path.read_text()):
                patch=item['patch_code']
                try:candidates.append(replacement_diff(workspace,dataset[a.bug],patch,a.variant))
                except (KeyError,ValueError,TypeError) as exc:
                    records.append({'patch_normalization_error':str(exc)})
    candidates=list(dict.fromkeys(p for p in candidates if p))
    evaluations=[evaluate_patch(project,number,patch,directory/'final-evaluation') for patch in candidates]
    save(directory/'normalized-patches.json',[{'patch':patch,'evaluation':evaluation} for patch,evaluation in zip(candidates,evaluations)])
    save(a.result_file,{'backend':a.backend,'bug_id':a.bug,'condition':a.condition,'exit_code':proc.returncode,'records':records,'evaluations':evaluations,'candidate_selection':'Native full-suite plausible outputs; RepairAgent stops at first success; final unified evaluation','correctness':'uncertain','source_dir':str(checkout)})
    raise SystemExit(proc.returncode)


if __name__=='__main__':main()
