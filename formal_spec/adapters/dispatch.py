from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

from ..models import DependencySlice
from ..tools import ROOT

VALID_MODES={'baseline','natural','natural_dependencies','formal','formal_no_dependencies','formal_no_review','formal_no_expectations','presentation_jml','presentation_natural'}


def generate_backend_spec(project_name,bug_index,localization_info,test_results,model='gpt-4o-mini',workspace='auto_gpt_workspace',max_attempts=3,mode=None,**kwargs):
    mode=mode or os.environ.get('FORMAL_SPEC_MODE','natural')
    if mode not in VALID_MODES:raise ValueError('Unknown specification mode: '+mode)
    if mode=='baseline':
        return {'success':True,'skipped':True,'prompt_section':'','spec_json':None,'spec_final_verdict':'SKIPPED','attempts_used':0,'max_attempts':max_attempts,'mode':mode}
    if mode.startswith('presentation_'):
        from ..experiments.replay import present
        from .defects4j import export
        registry=Path(os.environ['FORMAL_SPEC_REPLAY_INDEX'])
        index=json.loads(registry.read_text())
        bug_id=f'{project_name}-{bug_index}'
        checkout=Path(workspace).resolve()/f'{project_name.lower()}_{bug_index}_buggy'
        roots=[str(checkout/export(checkout,name)) for name in ('dir.src.classes','dir.src.tests')]
        return present(Path(index[bug_id]),mode.removeprefix('presentation_'),bug_id,roots)
    from .. import legacy_generator
    if mode=='natural':
        result=legacy_generator.generate_natural_spec(project_name,bug_index,localization_info,test_results,model,workspace,max_attempts=max_attempts,**kwargs)
        result['mode']=mode
        return result
    from .defects4j import prepare
    from ..llm import OpenAIClient
    from ..pipeline import Pipeline
    output=Path(os.environ.get('FORMAL_SPEC_OUTPUT',str(ROOT/'runs/formal')))
    try:
        checkout=Path(workspace).resolve()/f'{project_name.lower()}_{bug_index}_buggy'
        bundle,dependency=prepare(project_name,str(bug_index),checkout,output/('preparation-'+uuid.uuid4().hex))
        if mode=='natural_dependencies':
            # Maintain the existing generator and reviewer with dependency evidence.
            if dependency.status!='PASS':raise RuntimeError('Dependency analysis failed')
            from ..rendering import dependency_context
            text=dependency_context(dependency)
            result=legacy_generator.generate_natural_spec(project_name,bug_index,localization_info,test_results,model,workspace,max_attempts=max_attempts,dependency_context=text,**kwargs)
            if result.get('success'):result['prompt_section']+='\n## Dependency chain\n'+text
        else:
            client=OpenAIClient(model)
            effective=dependency
            if mode=='formal_no_dependencies':
                effective=DependencySlice({},status='NOT_APPLICABLE',configuration={'ablation':'dependency input withheld; original graph and its status saved during preparation'})
                bundle.metadata.pop('assertion_criteria',None)
            from ..validation.runtime import Defects4JRunner
            # Runtime contract checks and the agentic writer apply to every
            # formal condition; the ablation names only remove their own layer.
            agent_steps=int(os.environ.get('FORMAL_SPEC_AGENT_STEPS','40'))
            runner=Defects4JRunner(checkout)
            result=Pipeline(client,client,output,max_attempts,skip_review=mode=='formal_no_review',skip_expectations=mode=='formal_no_expectations',skip_dependencies=mode=='formal_no_dependencies',
                            runner=runner,skip_runtime=mode=='formal_no_expectations',agent_steps=agent_steps).run(bundle,effective)
        result.update(project_name=project_name,bug_index=bug_index,mode=mode)
        return result
    except Exception as exc:
        return {'success':False,'prompt_section':'','spec_json':None,'failure_reason':'FORMAL_PREPARATION_FAILED','error':str(exc),'project_name':project_name,'bug_index':bug_index,'mode':mode,'attempts_used':0,'max_attempts':max_attempts}
