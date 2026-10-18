import hashlib
import json
from pathlib import Path

import pytest

from formal_spec.experiments.gateway import Ledger
from formal_spec.experiments.runner import job_plan
from formal_spec.experiments.freeze import freeze,verify_freeze,source_snapshot,config_digest,verify_development_gate
from formal_spec.experiments.analysis import paired_analysis
from formal_spec.experiments.quality import score
from formal_spec.experiments.replay import present
from formal_spec.experiments.review import attach_labels,create_packet
from formal_spec.models import FormalSpecBundle,to_dict,DependencySlice
from formal_spec.source import build_evidence
from formal_spec.pipeline import save


def test_native_five_completions_and_embedding_share_one_cap(tmp_path):
    ledger=Ledger('chat',20000,{'input':1,'output':2,'embedding':.1},.04,tmp_path/'ledger.json','embed')
    five=ledger.reserve({'model':'chat','messages':[],'n':5,'max_tokens':100})
    assert five[0]>=500 and not ledger.exact
    ledger.reconcile(five,{'usage':{'prompt_tokens':30,'completion_tokens':70}},200)
    embedding=ledger.reserve({'model':'embed','input':['abc']},'embedding')
    ledger.reconcile(embedding,{'usage':{'prompt_tokens':3,'total_tokens':3}},200,'embedding')
    assert ledger.tokens==103 and ledger.cost==pytest.approx(.0001703) and ledger.exact
    bad=ledger.reserve({'model':'chat','messages':[],'max_tokens':100})
    ledger.reconcile(bad,{'usage':{'prompt_tokens':'not-a-number','completion_tokens':1}},200)
    assert not ledger.exact and ledger.tokens>=bad[0]+103


def test_interleave_all_conditions_before_next_repetition():
    manifest={'datasets':{'pilot':[{'bug_id':'A'},{'bug_id':'B'}]},'backends':['x'],
              'conditions':['baseline','natural','natural_dependencies','formal'],'repetitions':2,'manifest_hash':'hash'}
    rows=list(job_plan(manifest,'pilot'))
    assert {r['condition'] for r in rows[:4]}==set(manifest['conditions'])
    assert {r['repetition'] for r in rows[:4]}=={0}
    assert rows[0]['condition']!=rows[4]['condition']
    assert len({(r['bug_id'],r['condition'],r['repetition']) for r in rows})==16


def test_freeze_requires_complete_pilot_and_unchanged_source(tmp_path,monkeypatch):
    import formal_spec.experiments.freeze as module
    snapshot={'sha256':'source','files':{'one.py':'digest'}}
    monkeypatch.setattr(module,'source_snapshot',lambda:snapshot)
    monkeypatch.setattr(module,'verify_development_gate',lambda *args:None)
    manifest={'manifest_hash':'manifest','conditions':['formal','natural'],'datasets':{'pilot':[{'bug_id':'A'}]}}
    config={'model':'m','budget_usd':1}
    row={'bug_id':'A','backend':'x','condition':'formal','repetition':0,'manifest_hash':'manifest','source_digest':'source','status':'completed','actual_cost_usd':.1,'model':'m','chat_requests':1}
    with pytest.raises(ValueError,match='every selected bug'):freeze(manifest,config,[row],tmp_path/'incomplete.json')
    rows=[row,{**row,'condition':'natural'}]
    frozen=tmp_path/'frozen.json';freeze(manifest,config,rows,frozen)
    config['freeze_file']=str(frozen)
    assert verify_freeze(manifest,config)['pilot_jobs']==2
    snapshot['sha256']='changed'
    with pytest.raises(ValueError,match='Source changed'):verify_freeze(manifest,config)


def test_planned_analysis_rejects_missing_repetition():
    manifest={'manifest_hash':'m','repetitions':3,'datasets':{'formal':[{'bug_id':'A'}]}}
    config={'repetitions':3}
    rows=[{'backend':'x','bug_id':'A','condition':c,'repetition':0,'manifest_hash':'m','config_hash':config_digest(config),'source_digest':'s'} for c in ('formal','natural')]
    with pytest.raises(ValueError,match='full planned'):paired_analysis(rows,manifest=manifest,config=config)


def test_quality_distinguishes_false_accept_reject_and_unknown():
    mapping=[{'candidate_id':'c','predictions':{'checks':[{'clause_id':i,'check':'symbols','status':s} for i,s in [('1','PASS'),('2','FAIL'),('3','UNKNOWN')]]}}]
    labels=[{'candidate_id':'c','clause_id':i,'check':'symbols','expected':s,'reviewer':'fixture-label','reason':'controlled error case'} for i,s in [('1','FAIL'),('2','PASS'),('3','PASS')]]
    result=score(mapping,labels)['checks']['symbols']
    assert result['false_accepts']==1 and result['false_rejects']==1
    assert result['unknown_prediction_rate']==pytest.approx(1/3)
    with pytest.raises(ValueError,match='No independently labeled'):score(mapping,[])


def test_same_contract_replay_preserves_evidence_and_rejects_tampering(tmp_path):
    sources=tmp_path/'sources';sources.mkdir()
    (sources/'A.java').write_text('class A { public static int value(int x) { return x + 1; } }')
    bundle=build_evidence('fixture',str(tmp_path),[str(sources)],['A.value(int)'],[])
    dependency=DependencySlice({},status='PASS')
    data={'behaviors':[{'id':'b','method':'A.value(int)','kind':'normal_behavior','clauses':[{'id':'c','kind':'ensures','expression':r'\result == x + 1','evidence_ids':['code:A.value(int)'],'requirement_id':'r'}]}],'required_requirements':['r']}
    spec=FormalSpecBundle.from_dict(data)
    directory=tmp_path/'accepted';directory.mkdir()
    save(directory/'evidence.json',to_dict(bundle));save(directory/'dependencies.json',to_dict(dependency))
    save(directory/'1-contract.json',to_dict(spec))
    report={'accepted':True,'checks':[{'clause_id':'c','check':name,'status':'PASS','reason':'Controlled replay fixture'} for name in ('subset_syntax','jml_syntax_types','symbols','purity','evidence_review','test_expectation','evidence_references')]}
    save(directory/'1-validation.json',report)
    input_hash=hashlib.sha256(json.dumps({'bundle':to_dict(bundle),'dependency':to_dict(dependency)},sort_keys=True).encode()).hexdigest()
    save(directory/'result.json',{'success':True,'spec_final_verdict':'ACCEPT','bug_id':'fixture','spec_json':to_dict(spec),'attempts_used':1,'input_hash':input_hash,'validation_hash':hashlib.sha256(json.dumps(report,sort_keys=True).encode()).hexdigest()})
    jml=present(directory/'result.json','jml','fixture',[str(sources)])
    natural=present(directory/'result.json','natural','fixture',[str(sources)])
    assert jml['accepted_contract_hash']==natural['accepted_contract_hash']
    assert r'\result' in jml['prompt_section'] and 'the return value' in natural['prompt_section']
    assert jml['prompt_section'].split('## Relevant dependencies')[1]==natural['prompt_section'].split('## Relevant dependencies')[1]
    (sources/'A.java').write_text('class A { public static int value(int x) { return x - 1; } }')
    with pytest.raises(ValueError,match='source corpus'):present(directory/'result.json','natural','fixture',[str(sources)])


def test_blind_review_deduplicates_and_keeps_partly_unreviewed_runs_uncertain(tmp_path):
    record={'bug_id':'fixture','backend':'repairagent','condition':'formal','repetition':0,'synthetic':True}
    patches=[]
    for patch in ('controlled patch one','controlled patch two'):
        h=hashlib.sha256(patch.encode()).hexdigest()
        patches.append({**record,'patch':patch,'evaluation':{'bug_id':'fixture','patch_hash':h,'plausible':True,'trigger_status':'PASS','full_suite_status':'PASS'}})
    mapping=create_packet(patches+[patches[0]],tmp_path/'packet')
    assert len(mapping)==3 and len(list((tmp_path/'packet').glob('patch-*.json')))==2
    for p in (tmp_path/'packet').glob('patch-*.json'):
        blind=json.loads(p.read_text());assert 'backend' not in blind and 'condition' not in blind
    record['evaluations']=[p['evaluation'] for p in patches]
    one=mapping[0]
    labels=[{'patch_id':one['patch_id'],'verdict':'incorrect','reviewer':'controlled fixture','reason':'known failing case'}]
    for order in (mapping,list(reversed(mapping))):
        assert attach_labels([dict(record)],order,labels)[0]['correctness']=='uncertain'
    other=next(m for m in mapping if m['patch_id']!=one['patch_id'])
    labels.append({'patch_id':other['patch_id'],'verdict':'correct','reviewer':'controlled fixture','reason':'known valid case'})
    assert attach_labels([dict(record)],mapping,labels)[0]['correctness']=='correct'


def test_development_gate_rejects_missing_or_unknown_preregistered_bugs(tmp_path,monkeypatch):
    import formal_spec.experiments.freeze as module
    monkeypatch.setattr(module,'analysis_digest',lambda:'jar')
    manifest={'manifest_hash':'m','datasets':{'development':[{'bug_id':'A'},{'bug_id':'B'}]}}
    gate={'synthetic':False,'preparation_gate_passed':True,'manifest_hash':'m','source_digest_end':'s','source_unchanged':True,'analysis_jar_sha256':'jar','analysis_jar_unchanged':True,
          'results':[{'bug_id':'A','status':'PASS'}]}
    path=tmp_path/'gate.json';save(path,gate);config={'development_gate_file':str(path)}
    with pytest.raises(ValueError,match='every preregistered'):verify_development_gate(manifest,config,{'sha256':'s'})
    gate['results'].append({'bug_id':'B','status':'UNKNOWN'});save(path,gate)
    with pytest.raises(ValueError,match='without excluding'):verify_development_gate(manifest,config,{'sha256':'s'})
    gate['results'][1]['status']='PASS';save(path,gate)
    assert verify_development_gate(manifest,config,{'sha256':'s'})['preparation_gate_passed']
    gate['analysis_jar_sha256']='changed';save(path,gate)
    with pytest.raises(ValueError,match='analysis JAR'):verify_development_gate(manifest,config,{'sha256':'s'})


def test_source_snapshot_tracks_native_prompt_assets(tmp_path):
    native=tmp_path/'repair_agent';native.mkdir()
    for name in ('commands_interface.json','states_description.json','hints.txt','construct_commands_descriptions.py','cycle_instruction_text.txt'):
        path=native/name;path.write_text('original')
        first=source_snapshot(tmp_path)
        assert 'repair_agent/'+name in first['files']
        path.write_text('changed')
        assert first['sha256']!=source_snapshot(tmp_path)['sha256']
    first=source_snapshot(tmp_path)
    (native/'commands_by_state.json').write_text('generated runtime output')
    assert first==source_snapshot(tmp_path)
