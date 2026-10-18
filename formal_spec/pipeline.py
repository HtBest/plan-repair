from __future__ import annotations

from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4
import time

from . import SCHEMA_VERSION
from .generation import generate,review
from .generation import GENERATION_SYSTEM,REVIEW_SYSTEM
from .models import DependencySlice, FormalSpecBundle, to_dict
from .rendering import render
from .validation.checker import validate


def save(path: Path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+uuid4().hex+'.pending')
    try:
        temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2,default=str)+'\n')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Pipeline:
    def __init__(self,generator,assessor,output: Path,max_attempts: int=3,pure_allowlist: list[str] | None=None,skip_review=False,skip_expectations=False,skip_dependencies=False,runner=None,skip_runtime=False,agent_steps: int=0):
        if max_attempts<1:raise ValueError('max_attempts must be positive')
        self.generator=generator;self.assessor=assessor;self.output=output;self.max_attempts=max_attempts
        self.pure_allowlist=pure_allowlist or [];self.skip_review=skip_review;self.skip_expectations=skip_expectations
        self.skip_dependencies=skip_dependencies
        # runner: project test runner for the runtime contract check.
        # agent_steps>0: the generator iterates with checking tools (agent.py).
        self.runner=runner;self.skip_runtime=skip_runtime;self.agent_steps=agent_steps

    def run(self,bundle,dependency: DependencySlice) -> dict:
        started=time.monotonic();active_start=started
        token=uuid4().hex
        directory=self.output/bundle.bug_id/token
        directory.mkdir(parents=True,exist_ok=False)
        save(directory/'evidence.json',to_dict(bundle));save(directory/'dependencies.json',to_dict(dependency))
        attempts=[];usage=[];feedback='';spec=None;report=None
        result={'success':False,'schema_version':SCHEMA_VERSION,'prompt_section':'','spec_json':None,'failure_reason':None,'attempts':attempts,'attempts_used':0,'max_attempts':self.max_attempts,'bug_id':bundle.bug_id,'artifact_dir':str(directory),'usage':usage,'spec_final_verdict':'FAILED'}
        result['input_hash']=hashlib.sha256(json.dumps({'bundle':to_dict(bundle),'dependency':to_dict(dependency)},sort_keys=True).encode()).hexdigest()
        if dependency.status!='PASS' and not (self.skip_dependencies and dependency.status=='NOT_APPLICABLE'):
            result['elapsed_seconds']=time.monotonic()-started
            result['failure_reason']='DEPENDENCY_UNKNOWN';save(directory/'result.json',result);return result

        def record(response,stage,number,prompt):
            usage.append({'stage':stage,'attempt':number,'elapsed_seconds':time.monotonic()-active_start,'input_tokens':response.input_tokens,'output_tokens':response.output_tokens,'model':response.model})
            save(directory/f'{number}-{stage}-request.json',{'system':GENERATION_SYSTEM if stage=='generation' else REVIEW_SYSTEM,'prompt':prompt})
            save(directory/f'{number}-{stage}-response.json',{'content':response.content,'usage':usage[-1]})

        for number in range(1,self.max_attempts+1):
            result['attempts_used']=number
            try:
                active_start=time.monotonic()
                if self.agent_steps:
                    from .agent import AgentWriter,Toolbox
                    advisory=None
                    if self.assessor and not self.skip_review:
                        reviews=[0]
                        def advisory(s,n=number):
                            # Bounded so the writer cannot search for wording that
                            # merely satisfies the reviewer; the final review is a
                            # separate, fresh call.
                            if reviews[0]>=3:return {'checks':[],'missing_requirements':[],'note':'Advisory review limit (3 per attempt) reached; submit when deterministic checks pass.'}
                            reviews[0]+=1
                            data,response,prompt=review(self.assessor,s,bundle,dependency,on_response=lambda r,p:record(r,'advisory-review-'+str(reviews[0]),n,p))
                            return data
                    toolbox=Toolbox(bundle,dependency,self.runner,directory/f'{number}-agent',self.pure_allowlist,self.skip_expectations,self.skip_dependencies,self.skip_runtime,advisory)
                    def keep(transcript,steps,n=number):save(directory/f'{n}-agent-transcript.json',{'transcript':transcript,'usage':steps})
                    session=AgentWriter(self.generator,self.agent_steps).run(bundle,dependency,toolbox,feedback,record=keep)
                    for step in session['usage']:
                        usage.append({'stage':'generation','attempt':number,'agent_step':step['step'],'elapsed_seconds':None,'input_tokens':step['input_tokens'],'output_tokens':step['output_tokens'],'model':step['model']})
                    attempts.append({'attempt':number,'stage':'agent','steps':session['steps'],'submitted':session['submitted'],'elapsed_seconds':session['elapsed_seconds']})
                    spec=session['spec']
                    if spec is None:
                        if session['last_contract'] is None:raise ValueError('Agent produced no contract in '+str(session['steps'])+' steps')
                        spec=FormalSpecBundle.from_dict(session['last_contract'] if isinstance(session['last_contract'],dict) else json.loads(session['last_contract']))
                else:
                    spec,response,prompt=generate(self.generator,bundle,dependency,feedback,on_response=lambda r,p:record(r,'generation',number,p))
                save(directory/f'{number}-contract.json',to_dict(spec))

                def judge(s,b,d):
                    nonlocal active_start
                    active_start=time.monotonic()
                    data,response,prompt=review(self.assessor,s,b,d,on_response=lambda r,p:record(r,'assessment',number,p))
                    return data

                validation_start=time.monotonic()
                report=validate(spec,bundle,dependency,directory/f'{number}-validation',reviewer=judge if self.assessor else None,pure_allowlist=self.pure_allowlist,skip_review=self.skip_review,skip_expectations=self.skip_expectations,skip_dependencies=self.skip_dependencies,runner=self.runner,skip_runtime=self.skip_runtime)
                save(directory/f'{number}-validation.json',to_dict(report))
                attempts.append({'attempt':number,'stage':'verify','elapsed_seconds':time.monotonic()-validation_start,'verdict':'ACCEPT' if report.accepted else 'REJECT'})
                if report.accepted:
                    result.update(success=True,spec_json=to_dict(spec),prompt_section=render(spec,dependency),spec_final_verdict='ACCEPT',spec_verifier_summary='Passed configured checks; not a correctness proof',failure_reason=None)
                    result['validation_hash']=hashlib.sha256(json.dumps(to_dict(report),sort_keys=True).encode()).hexdigest()
                    break
                # The previous contract plus its blocking problems; an agentic
                # writer continues from there instead of starting over.
                feedback=json.dumps({'previous_contract':to_dict(spec),'problems':[to_dict(c) for c in report.checks if c.status.value in ('FAIL','UNKNOWN')]},ensure_ascii=False)
                result['failure_reason']='EXHAUSTED_REJECTS'
            except Exception as exc:
                feedback=str(exc)
                attempts.append({'attempt':number,'stage':'generation_or_validation','verdict':'ERROR','reason':feedback})
                result['failure_reason']='GENERATION_OR_VALIDATION_ERROR'
        result['input_tokens']=sum(x['input_tokens'] for x in usage)
        result['output_tokens']=sum(x['output_tokens'] for x in usage)
        result['elapsed_seconds']=time.monotonic()-started
        # The agentic writer may add verbatim read sources to the evidence;
        # persist the final bundle so the recorded hash matches evidence.json.
        save(directory/'evidence.json',to_dict(bundle))
        result['input_hash']=hashlib.sha256(json.dumps({'bundle':to_dict(bundle),'dependency':to_dict(dependency)},sort_keys=True).encode()).hexdigest()
        save(directory/'result.json',result)
        if result['success']:(directory/'prompt.txt').write_text(result['prompt_section'])
        return result
