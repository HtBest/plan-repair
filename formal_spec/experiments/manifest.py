from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random

from ..tools import ROOT
from ..pipeline import save

CONDITIONS=['baseline','natural','natural_dependencies','formal']


def catalog():
    sf=json.loads((ROOT/'ReInFix/D4J_dataset/defects4j-sf.json').read_text())
    mf=json.loads((ROOT/'ReInFix/D4J_dataset/defects4j-mf.json').read_text())
    data=[]
    for kind,dataset in [('sf',sf),('mf',mf)]:
        for bug,entry in dataset.items():
            # Fixed code and developer patch fields are deliberately never exported.
            project=bug.rsplit('-',1)[0]
            text=str(entry.get('trigger_test',''))
            docs=entry.get('buggy_code_comment','') if kind=='sf' else ''
            meta=ROOT/'data/buggy-lines'/f'{bug}.buggy.lines'
            if not meta.is_file():continue
            data.append({'bug_id':bug,'project':project,'variant':kind,'failure_type':'assertion' if ('Assertion' in text or 'expected:' in text or 'assert' in text.lower()) else 'exception','documentation':'present' if docs else 'missing'})
    # A bug present in both variants gets one deterministic variant only.
    by_id={}
    for row in data:by_id.setdefault(row['bug_id'],row)
    return sorted(by_id.values(),key=lambda x:x['bug_id'])


def create_manifest(output: Path,seed=621,development=10,pilot=20,formal=100):
    if output.exists():raise FileExistsError('Refusing to overwrite frozen manifest')
    rng=random.Random(seed);buckets={}
    for row in catalog():
        key=(row['project'],row['variant'],row['failure_type'],row['documentation'])
        buckets.setdefault(key,[]).append(row)
    for bucket in buckets.values():rng.shuffle(bucket)
    ordered=[]
    while any(buckets.values()):
        keys=sorted(buckets);rng.shuffle(keys)
        for key in keys:
            if buckets[key]:ordered.append(buckets[key].pop())
    sizes=[development,pilot,formal]
    if any(n<0 for n in sizes) or sum(sizes)>len(ordered):raise ValueError('Invalid sample sizes')
    sets={};offset=0
    for name,n in zip(('development','pilot','formal'),sizes):sets[name]=ordered[offset:offset+n];offset+=n
    payload={'schema_version':'1.0','seed':seed,'source_revision':'549e689df93040fe1ec1702dbd7aef46f4c148e6','eligible_catalog_count':len(ordered),'conditions':CONDITIONS,'backends':['repairagent','reinfix'],'repetitions':3,'datasets':sets,'selection_policy':'Project/variant/failure/documentation stratified round robin; failures retained in denominator'}
    payload['manifest_hash']=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
    save(output,payload)
    return payload
