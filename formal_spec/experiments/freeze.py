"""Freeze source/configuration only after complete, non-synthetic pilot records."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..pipeline import save
from ..tools import ROOT, tool_path


def analysis_digest():
    path=tool_path('analysis_jar')
    if not path.is_file():return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def config_digest(config):
    return digest({k:v for k,v in config.items() if k!='freeze_file'})


def verify_development_gate(manifest,config,snapshot):
    path=config.get('development_gate_file')
    if not path:raise ValueError('Pilot/formal runs require development_gate_file from successful preregistered preparation')
    gate=json.loads(Path(path).read_text())
    expected={r['bug_id'] for r in manifest['datasets']['development']}
    rows=gate.get('results',[])
    if gate.get('synthetic') or not gate.get('preparation_gate_passed') or gate.get('manifest_hash')!=manifest['manifest_hash']:
        raise ValueError('Development preparation gate is incomplete or from a different manifest')
    if gate.get('source_digest_end')!=snapshot['sha256'] or not gate.get('source_unchanged'):
        raise ValueError('Development preparation does not verify current source')
    if {r['bug_id'] for r in rows}!=expected or len(rows)!=len(expected) or any(r['status']!='PASS' for r in rows):
        raise ValueError('Development gate must include every preregistered defect without excluding failures')
    if not gate.get('analysis_jar_sha256') or gate['analysis_jar_sha256']!=analysis_digest() or not gate.get('analysis_jar_unchanged'):
        raise ValueError('Development preparation does not verify the current analysis JAR')
    return gate


def source_snapshot(root=ROOT):
    paths=['formal_spec','java-analysis','repair_agent/autogpt','repair_agent/repairagent.py',
           'repair_agent/hyperparams.json','ReInFix/src','ReInFix/hyperparams.json',
           'ReInFix/D4J_dataset','data/buggy-lines','experiments/configs','experiments/manifests',
           'environment','scripts','tests','pyproject.toml']
    paths += ['repair_agent/commands_interface.json','repair_agent/states_description.json',
              'repair_agent/hints.txt','repair_agent/construct_commands_descriptions.py',
              'repair_agent/cycle_instruction_text.txt','repair_agent/scripts']
    files={}
    for relative in paths:
        path=root/relative
        for file in ([path] if path.is_file() else path.rglob('*')):
            if not file.is_file() or set(file.relative_to(root).parts)&{'target','__pycache__','.runtime','output','spec_logs'}:continue
            if file.name.startswith('.env') or file.suffix in ('.key','.pem','.secret','.pyc','.log'):continue
            if file.name=='local-doctor.json':continue
            if file.is_relative_to(root/'experiments/configs') and not file.name.endswith('.example.json'):continue
            files[str(file.relative_to(root))]=hashlib.sha256(file.read_bytes()).hexdigest()
    return {'sha256':digest(files),'files':files}


def freeze(manifest,config,pilot_records,output: Path):
    if output.exists():raise FileExistsError('A frozen configuration cannot be overwritten')
    snapshot=source_snapshot()
    verify_development_gate(manifest,config,snapshot)
    bugs={r['bug_id'] for r in manifest['datasets']['pilot']}
    conditions=set(manifest['conditions'])
    selected=[r for r in pilot_records if r.get('bug_id') in bugs]
    if not selected or any(r.get('synthetic') for r in selected):raise ValueError('A real completed pilot is required')
    keys=set()
    for r in selected:
        key=(r['bug_id'],r['backend'],r['condition'],r['repetition'])
        if key in keys:raise ValueError('Duplicate pilot result')
        keys.add(key)
        if r.get('manifest_hash')!=manifest['manifest_hash'] or r.get('source_digest')!=snapshot['sha256']:
            raise ValueError('Pilot manifest/source provenance differs from current source')
        if r.get('status') in ('infrastructure_failure','timeout') or not r.get('status'):
            raise ValueError('Resolve pilot infrastructure/timeouts before freezing')
        if r.get('actual_cost_usd') is None:raise ValueError('Pilot cost must be measured before freezing')
        if r['condition'] in ('baseline','natural') and not r.get('chat_requests',0):
            raise ValueError('Baseline/NL pilot tasks must actually exercise the model and backend')
    backends={r['backend'] for r in selected};repeats={r['repetition'] for r in selected}
    expected={(bug,backend,c,rep) for bug in bugs for backend in backends for c in conditions for rep in repeats}
    if keys!=expected:raise ValueError('Pilot must cover every selected bug and all primary conditions')
    if any(r.get('model')!=config.get('model') for r in selected):raise ValueError('Freeze model must match pilot model')
    artifact={'schema_version':'1.0','manifest_hash':manifest['manifest_hash'],'config_hash':config_digest(config),
              'source_snapshot':snapshot,'pilot_records_hash':digest(selected),'pilot_jobs':len(selected),
              'pilot_backends':sorted(backends),'pilot_cost_usd':sum(r['actual_cost_usd'] for r in selected),
              'status':'FROZEN'}
    save(output,artifact);return artifact


def verify_freeze(manifest,config):
    path=config.get('freeze_file')
    if not path:raise ValueError('Formal experiments require freeze_file from a completed pilot')
    frozen=json.loads(Path(path).read_text())
    if frozen.get('status')!='FROZEN' or frozen.get('manifest_hash')!=manifest['manifest_hash'] or frozen.get('config_hash')!=config_digest(config):
        raise ValueError('Frozen manifest/configuration mismatch')
    if frozen['source_snapshot']['sha256']!=source_snapshot()['sha256']:raise ValueError('Source changed after freezing; repeat pilot verification')
    return frozen
