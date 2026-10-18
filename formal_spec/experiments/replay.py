"""Present one accepted, evidence-matched contract in two controlled formats."""
import hashlib
import json
from pathlib import Path

from ..models import evidence_from_dict,FormalSpecBundle,DependencySlice,to_dict
from ..source import SourceIndex,source_digest
from ..rendering import render
from ..tools import ROOT


def present(result_file: Path,presentation: str,bug_id: str,source_roots: list[str]):
    result_file=result_file.resolve()
    if not result_file.is_relative_to(ROOT.parent):raise ValueError('Accepted contract artifacts must be inside project')
    result=json.loads(result_file.read_text());directory=result_file.parent
    if not result.get('success') or result.get('spec_final_verdict')!='ACCEPT' or result.get('bug_id')!=bug_id:
        raise ValueError('Replay requires an accepted contract for this exact defect')
    bundle=evidence_from_dict(json.loads((directory/'evidence.json').read_text()))
    dependency=DependencySlice(**json.loads((directory/'dependencies.json').read_text()))
    expected=hashlib.sha256(json.dumps({'bundle':to_dict(bundle),'dependency':to_dict(dependency)},sort_keys=True).encode()).hexdigest()
    if result.get('input_hash')!=expected:raise ValueError('Accepted evidence/dependency artifacts changed')
    report=json.loads((directory/(str(result['attempts_used'])+'-validation.json')).read_text())
    if result.get('validation_hash')!=hashlib.sha256(json.dumps(report,sort_keys=True).encode()).hexdigest():raise ValueError('Accepted validation artifact changed or lacks provenance')
    if not report.get('accepted') or not report.get('checks') or any(c['status'] not in ('PASS','NOT_APPLICABLE') or c.get('reason')=='Explicit ablation' for c in report['checks']):
        raise ValueError('Replay requires complete validation, without validation ablations')
    spec=FormalSpecBundle.from_dict(result['spec_json'])
    for behavior in spec.behaviors:
        for clause in behavior.clauses:
            checked={c.get('check') for c in report['checks'] if c.get('clause_id')==clause.id}
            if not {'subset_syntax','jml_syntax_types','symbols','purity','evidence_review','test_expectation','evidence_references'}<=checked:
                raise ValueError('Replay validation does not cover every clause and validation layer')
    candidate=json.loads((directory/(str(result['attempts_used'])+'-contract.json')).read_text())
    if to_dict(spec)!=to_dict(FormalSpecBundle.from_dict(candidate)):raise ValueError('Accepted contract differs from validated candidate')
    index=SourceIndex(source_roots)
    if bundle.metadata.get('source_digest')!=source_digest(source_roots):raise ValueError('Replay source corpus differs from accepted evidence or lacks provenance')
    for e in bundle.evidence:
        prefix=next((p for p in ('code:','doc:','test-source:') if e.id.startswith(p)),None)
        if prefix:
            method=index.methods.get(e.id.removeprefix(prefix))
            if method is None or (method.javadoc if prefix=='doc:' else method.source)!=e.text:raise ValueError('Replay source/test evidence differs from current buggy checkout')
    return {**result,'prompt_section':render(spec,dependency,presentation=presentation),
            'presentation':presentation,'accepted_contract_hash':hashlib.sha256(json.dumps(to_dict(spec),sort_keys=True).encode()).hexdigest(),
            'shared_generation_artifact':str(result_file),'shared_generation_usage':result.get('usage',[]),
            'equivalence_status':'Deterministic AST translation; human equivalence spot-check still required',
            'usage':[],'input_tokens':0,'output_tokens':0,'mode':'presentation_'+presentation}
