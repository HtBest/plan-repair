"""Blind clause/check labeling and validator error rates (RQ3)."""
import csv
import json
from pathlib import Path

from ..pipeline import save

CHECKS=('subset_syntax','jml_syntax_types','symbols','purity','evidence_review','test_expectation')


def packet(candidates,output: Path):
    output.mkdir(parents=True,exist_ok=False)
    mapping=[];rows=[]
    for i,item in enumerate(candidates,1):
        directory=Path(item['artifact_dir']).resolve();attempt=int(item['attempt'])
        candidate_id='contract-'+str(i).zfill(5)
        contract=json.loads((directory/(str(attempt)+'-contract.json')).read_text())
        evidence=json.loads((directory/'evidence.json').read_text())
        dependencies=json.loads((directory/'dependencies.json').read_text())
        predictions=json.loads((directory/(str(attempt)+'-validation.json')).read_text())
        # Candidate list and sampling policy must be saved before selecting labels.
        save(output/(candidate_id+'.json'),{'candidate_id':candidate_id,'contract':contract,'evidence':evidence,'dependencies':dependencies})
        mapping.append({'candidate_id':candidate_id,'artifact_dir':str(directory),'attempt':attempt,'predictions':predictions})
        for behavior in contract['behaviors']:
            for clause in behavior['clauses']:
                for check in CHECKS:rows.append([candidate_id,clause['id'],check,'','',''])
    save(output.parent/(output.name+'-predictions.json'),mapping)
    with (output/'labels.csv').open('w',newline='') as handle:
        writer=csv.writer(handle);writer.writerow(['candidate_id','clause_id','check','expected','reviewer','reason']);writer.writerows(rows)
    return {'candidates':len(mapping),'clause_check_labels_requested':len(rows),'human_labels_completed':0}


def score(mapping,labels):
    # Multiple reviewers who disagree create an UNKNOWN reference label.
    votes={}
    for row in labels:
        if not row.get('expected'):continue
        if row['expected'] not in ('PASS','FAIL','UNKNOWN','NOT_APPLICABLE') or not row.get('reviewer') or not row.get('reason'):
            raise ValueError('Quality labels require a valid status, reviewer and reason')
        key=(row['candidate_id'],row['clause_id'],row['check'])
        votes.setdefault(key,[]).append(row['expected'])
    if not votes:raise ValueError('No independently labeled clauses; quality cannot be estimated')
    predictions={}
    for item in mapping:
        for check in item['predictions']['checks']:
            key=(item['candidate_id'],check['clause_id'],check['check'])
            if check['check'] in CHECKS:
                # If checks are repeated, retain their worst status.
                order={'FAIL':3,'UNKNOWN':2,'PASS':1,'NOT_APPLICABLE':0}
                before=predictions.get(key,'NOT_APPLICABLE')
                predictions[key]=max((before,check['status']),key=order.get)
    unknown_keys=set(votes)-set(predictions)
    if unknown_keys:raise ValueError('Labels lack matching recorded predictions: '+str(sorted(unknown_keys)))
    output={}
    for check in CHECKS:
        pairs=[(values[0] if len(set(values))==1 else 'UNKNOWN',predictions[key]) for key,values in votes.items() if key[2]==check]
        positives=sum(a=='PASS' for a,b in pairs);negatives=sum(a=='FAIL' for a,b in pairs)
        false_accept=sum(a=='FAIL' and b=='PASS' for a,b in pairs)
        false_reject=sum(a=='PASS' and b=='FAIL' for a,b in pairs)
        output[check]={'labeled':len(pairs),'confusion':{a+'->'+b:sum(x==a and y==b for x,y in pairs) for a,b in sorted(set(pairs))},
                       'false_accepts':false_accept,'false_rejects':false_reject,
                       'false_accept_rate':false_accept/negatives if negatives else None,
                       'false_reject_rate':false_reject/positives if positives else None,
                       'unknown_prediction_rate':sum(b=='UNKNOWN' for a,b in pairs)/len(pairs) if pairs else None}
    return {'labeled_pairs':len(votes),'recorded_prediction_pairs':len(predictions),'label_coverage':len(votes)/len(predictions),
            'scope':'Validator clause/check quality; not program-repair effectiveness','checks':output}
