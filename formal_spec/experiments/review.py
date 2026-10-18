"""Blind patch packets and independent, auditable correctness labels."""
from __future__ import annotations

import csv
import hashlib
import json
import random
from pathlib import Path

from ..pipeline import save


def create_packet(patches: list[dict],output: Path,seed=621):
    output.mkdir(parents=True,exist_ok=False)
    mapping=[];seen={}
    items=list(patches);random.Random(seed).shuffle(items)
    for item in items:
        if not item.get('evaluation',{}).get('plausible'):raise ValueError('Review packets require the unified evaluator to confirm plausibility')
        if item['evaluation'].get('trigger_status')!='PASS' or item['evaluation'].get('full_suite_status')!='PASS':raise ValueError('Review packets require complete trigger and full-suite records')
        key=(item['bug_id'],hashlib.sha256(item['patch'].encode()).hexdigest())
        if item['evaluation'].get('bug_id')!=item['bug_id'] or item['evaluation'].get('patch_hash')!=key[1]:raise ValueError('Patch and evaluation provenance disagree')
        if key not in seen:
            patch_id='patch-'+str(len(seen)+1).zfill(5);seen[key]=patch_id
            # No condition/backend/run name is exposed to the reviewer.
            save(output/(patch_id+'.json'),{'patch_id':patch_id,'bug_id':item['bug_id'],'patch':item['patch'],'instructions':'Compare expected behavior and reference patch; add independent tests when feasible. Passing tests alone is not correctness.'})
        mapping.append({'patch_id':seen[key],'bug_id':item['bug_id'],'backend':item['backend'],'condition':item['condition'],'repetition':item['repetition'],'patch_hash':key[1]})
    save(output.parent/(output.name+'-mapping.json'),mapping)
    with (output/'labels.csv').open('w',newline='') as handle:
        writer=csv.writer(handle);writer.writerow(['patch_id','reviewer','verdict','reason','additional_tests'])
        for patch_id in seen.values():writer.writerow([patch_id,'','uncertain','',''])
    return mapping


def attach_labels(records,mapping,labels):
    judgments={}
    known={m['patch_id'] for m in mapping}
    for row in labels:
        if row['patch_id'] not in known:raise ValueError('Label references an unknown blind patch ID')
        if row['verdict'] not in ('correct','incorrect','uncertain'):raise ValueError('Invalid correctness label')
        if row['verdict']!='uncertain' and (not row.get('reviewer') or not row.get('reason')):raise ValueError('Confirmed labels require reviewer and reason')
        judgments.setdefault(row['patch_id'],[]).append(row['verdict'])
    for record in records:
        patch_verdicts={}
        for item in mapping:
            if not all(record.get(k)==item.get(k) for k in ('bug_id','backend','condition','repetition')):continue
            verdicts=judgments.get(item['patch_id'],['uncertain'])
            verdict=verdicts[0] if len(set(verdicts))==1 else 'uncertain'
            if verdict=='correct' and not any(e.get('plausible') and e.get('full_suite_status')=='PASS' and e.get('trigger_status')=='PASS' and e.get('patch_hash')==item['patch_hash'] for e in record.get('evaluations',[])):
                raise ValueError('Correct label lacks matching full-suite evaluation')
            patch_verdicts[item['patch_hash']]=verdict
        hashes={e['patch_hash'] for e in record.get('evaluations',[]) if e.get('plausible')}
        if not hashes:record['correctness']='no_patch'
        elif any(patch_verdicts.get(h)=='correct' for h in hashes):record['correctness']='correct'
        elif all(patch_verdicts.get(h)=='incorrect' for h in hashes):record['correctness']='incorrect'
        else:record['correctness']='uncertain'
        record['patch_correctness_labels']=patch_verdicts
    return records
