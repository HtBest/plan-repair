from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path

import numpy as np
from scipy.stats import binomtest


def paired_analysis(records: list[dict],left='formal',right='natural',bootstrap_samples=10000,seed=621,manifest=None,config=None,split='formal'):
    """Cluster paired repeats by bug; do not treat repeats as independent bugs."""
    backends={r['backend'] for r in records if r.get('condition') in (left,right)}
    if len(backends)>1:raise ValueError('Analyze each backend separately')
    selected=[r for r in records if r.get('condition') in (left,right)]
    completeness='Paired observed records only; planned sample completeness not verified'
    if manifest is not None:
        from .freeze import config_digest
        if not config:raise ValueError('Manifest verification also requires the frozen run configuration')
        backend=next(iter(backends),None)
        bugs={r['bug_id'] for r in manifest['datasets'][split]}
        if config.get('bug_ids'):bugs=set(config['bug_ids'])
        expected={(backend,bug,condition,rep) for bug in bugs for condition in (left,right) for rep in range(config.get('repetitions',manifest['repetitions']))}
        observed={(r['backend'],r['bug_id'],r['condition'],r['repetition']) for r in selected}
        if observed!=expected:raise ValueError('Results do not cover the full planned sample/repetitions')
        if any(r.get('manifest_hash')!=manifest['manifest_hash'] or r.get('config_hash')!=config_digest(config) for r in selected):
            raise ValueError('Result manifest/configuration provenance mismatch')
        if len({r.get('source_digest') for r in selected})!=1 or not all(r.get('source_digest') for r in selected):raise ValueError('Results mix source versions or lack source provenance')
        completeness='Full planned sample and repetitions verified'
    grouped=defaultdict(lambda:defaultdict(dict))
    for r in records:
        if r.get('synthetic'):raise ValueError('Synthetic records cannot support effectiveness claims')
        if r.get('condition') not in (left,right):continue
        key=(r['backend'],r['bug_id'])
        repetition=r['repetition']
        if repetition in grouped[key][r['condition']]:raise ValueError('Duplicate result key')
        # Confirmation is an assessment label, never inferred from test passing.
        grouped[key][r['condition']][repetition]=int(r.get('correctness')=='correct')
    pairs=[]
    for key,conditions in grouped.items():
        if left not in conditions or right not in conditions:raise ValueError('Missing paired condition: '+str(key))
        if set(conditions[left])!=set(conditions[right]):raise ValueError('Unmatched repetitions: '+str(key))
        pairs.append((np.mean(list(conditions[left].values())),np.mean(list(conditions[right].values()))))
    if not pairs:raise ValueError('No completed paired records')
    values=np.array(pairs);differences=values[:,0]-values[:,1]
    rng=np.random.default_rng(seed)
    boot=np.mean(differences[rng.integers(0,len(pairs),(bootstrap_samples,len(pairs)))],axis=1)
    # Supplemental any-correct summary only; repeats' union is not the primary rate.
    wins=int(np.sum((values[:,0]>0)&(values[:,1]==0)))
    losses=int(np.sum((values[:,0]==0)&(values[:,1]>0)))
    def description(condition):
        rows=[r for r in selected if r['condition']==condition]
        plausible=[r for r in rows if r.get('plausible')]
        costs=[r['actual_cost_usd'] for r in rows if r.get('actual_cost_usd') is not None]
        elapsed=[r['elapsed_seconds'] for r in rows if r.get('elapsed_seconds') is not None]
        return {'runs':len(rows),'plausible_runs':len(plausible),'plausible_rate':len(plausible)/len(rows),
                'confirmed_correct_runs':sum(r.get('correctness')=='correct' for r in rows),
                'confirmed_incorrect_plausible_runs':sum(r.get('correctness')=='incorrect' for r in plausible),
                'unreviewed_or_uncertain_plausible_runs':sum(r.get('correctness') not in ('correct','incorrect') for r in plausible),
                'failure_status_counts':{status:sum(r.get('status')==status for r in rows) for status in sorted({str(r.get('status','unspecified')) for r in rows})},
                'measured_cost_total_usd':sum(costs),'unknown_cost_runs':len(rows)-len(costs),
                'elapsed_median_seconds':float(np.median(elapsed)) if elapsed else None}
    return {'unit':'backend/bug cluster','sample_completeness':completeness,'correctness_estimand':'Confirmed correct repairs per attempted run; unresolved plausible patches remain unconfirmed',
            'paired_bugs':len(pairs),'left':left,'right':right,'left_rate':float(values[:,0].mean()),'right_rate':float(values[:,1].mean()),'difference':float(differences.mean()),'confidence_interval_95':[float(x) for x in np.quantile(boot,[.025,.975])],'any_correct_wins':wins,'any_correct_losses':losses,'supplemental_exact_mcnemar_p':float(binomtest(wins,wins+losses,.5).pvalue) if wins+losses else 1.0,
            'descriptive':{left:description(left),right:description(right)}}


def holm(pvalues: dict[str,float]) -> dict[str,float]:
    output={};previous=0.;items=sorted(pvalues.items(),key=lambda x:x[1])
    for i,(name,value) in enumerate(items):
        previous=max(previous,min(1.,value*(len(items)-i)));output[name]=previous
    return output


def load_records(path: Path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
