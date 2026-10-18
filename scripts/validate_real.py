"""Prepare the preregistered development bugs without any model calls."""
import argparse
import json
from pathlib import Path
import sys
import time
import os

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from formal_spec.adapters.defects4j import prepare
from formal_spec.pipeline import save
from formal_spec.experiments.freeze import source_snapshot, analysis_digest


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--manifest',type=Path,default=Path('experiments/manifests/defects4j-v1.json'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--limit',type=int)
    p.add_argument('--checkout-root',type=Path)
    a=p.parse_args();a.output=a.output.resolve();a.output.mkdir(parents=True,exist_ok=False)
    manifest=json.loads(a.manifest.read_text());rows=manifest['datasets']['development']
    snapshot=source_snapshot();initial=snapshot['sha256'];initial_jar=analysis_digest()
    save(a.output/'source-snapshot.json',snapshot)
    metadata={'synthetic':False,'scope':'development preparation, not repair effectiveness','manifest_hash':manifest['manifest_hash'],
              'source_digest_start':initial,'analysis_jar_sha256':initial_jar,'call_graph':os.environ.get('FORMAL_SPEC_CALL_GRAPH','zero-one CFA'),
              'heap_model':os.environ.get('FORMAL_SPEC_HEAP_MODEL','type-field'),
              'heap_flow':os.environ.get('FORMAL_SPEC_HEAP_FLOW','flow-insensitive'),
              'slice_algorithm':os.environ.get('FORMAL_SPEC_SLICE_ALGORITHM','graph-reachability'),
              'reflection':os.environ.get('FORMAL_SPEC_REFLECTION','NONE'),
              'heap':os.environ.get('FORMAL_SPEC_HEAP','-Xmx4g')}
    if a.limit is not None:rows=rows[:a.limit]
    results=[]
    for row in rows:
        bug=row['bug_id'];project,number=bug.rsplit('-',1)
        workspace=(a.checkout_root.resolve() if a.checkout_root else a.output/'checkouts')/bug;artifacts=a.output/'artifacts'/bug
        started=time.monotonic()
        try:
            bundle,dep=prepare(project,number,workspace,artifacts,checkout=not workspace.exists())
            result={**row,'status':dep.status,'nodes':len(dep.nodes),'edges':len(dep.edges),
                    'unknowns':dep.unknowns,'expectations_resolved':sum(t.status=='RESOLVED' for t in bundle.expectations),
                    'expectations_unknown':sum(t.status!='RESOLVED' for t in bundle.expectations),'artifacts':str(artifacts)}
            configs=[dep.configuration]+[v for v in dep.configuration.values() if isinstance(v,dict)]
            result['unresolved_calls_in_slice']=sorted({call for config in configs for call in config.get('unresolved_in_slice',[])})
        except Exception as exc:result={**row,'status':'INFRASTRUCTURE_FAILURE','error':str(exc)[-6000:]}
        result['elapsed_seconds']=time.monotonic()-started;results.append(result)
        save(a.output/'preparation-results.json',{**metadata,'results':results})
        print(json.dumps(result),flush=True)
    final=source_snapshot()['sha256']
    final_jar=analysis_digest()
    passed=sum(r['status']=='PASS' for r in results)
    summary={**metadata,'source_digest_end':final,'source_unchanged':initial==final,
             'analysis_jar_sha256_end':final_jar,'analysis_jar_unchanged':bool(initial_jar) and initial_jar==final_jar,
             'passed':passed,'total':len(results),
             'preparation_gate_passed':bool(results) and passed==len(results) and initial==final and bool(initial_jar) and initial_jar==final_jar,'results':results}
    save(a.output/'preparation-results.json',summary)
    print(json.dumps({k:v for k,v in summary.items() if k!='results'}),flush=True)
    raise SystemExit(0 if summary['preparation_gate_passed'] else 2)


if __name__=='__main__':main()
