from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import shutil
import subprocess

from .tools import ROOT,tool_path
from .models import evidence_from_dict,DependencySlice
from .pipeline import Pipeline,save
from .llm import OpenAIClient


def doctor():
    versions={}
    for package in ('lark','tree-sitter','tree-sitter-java','openai','pytest'):
        try:versions[package]=importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:versions[package]=None
    return {'python':__import__('sys').version,'packages':versions,'tools':{name:{'path':str(tool_path(name)),'exists':tool_path(name).exists()} for name in ('analysis_jar','openjml','jacoco_agent','jacoco_cli','defects4j')},'credentials':{'openai_configured':bool(os.environ.get('OPENAI_API_KEY'))},'java':shutil.which('java')}


def main(argv=None):
    parser=argparse.ArgumentParser(description='Shared formal specification and experiment tools')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('doctor')
    manifest=sub.add_parser('manifest');manifest.add_argument('output',type=Path);manifest.add_argument('--seed',type=int,default=621)
    prepare=sub.add_parser('prepare');prepare.add_argument('project');prepare.add_argument('bug');prepare.add_argument('workspace',type=Path);prepare.add_argument('output',type=Path);prepare.add_argument('--checkout',action='store_true')
    generate=sub.add_parser('generate');generate.add_argument('evidence',type=Path);generate.add_argument('dependencies',type=Path);generate.add_argument('output',type=Path);generate.add_argument('--model',required=True);generate.add_argument('--attempts',type=int,default=3)
    analyze=sub.add_parser('analyze');analyze.add_argument('results',type=Path);analyze.add_argument('output',type=Path);analyze.add_argument('--left',default='formal');analyze.add_argument('--right',default='natural');analyze.add_argument('--backend',choices=('repairagent','reinfix'))
    analyze.add_argument('--manifest',type=Path);analyze.add_argument('--config',type=Path);analyze.add_argument('--split',choices=('pilot','formal'),default='formal')
    run=sub.add_parser('run');run.add_argument('manifest',type=Path);run.add_argument('config',type=Path);run.add_argument('output',type=Path);run.add_argument('--split',choices=('development','pilot','formal'),default='pilot');run.add_argument('--limit',type=int);run.add_argument('--parallel',type=int,help='Override max_parallel_jobs from the config')
    evaluate=sub.add_parser('evaluate');evaluate.add_argument('project');evaluate.add_argument('bug');evaluate.add_argument('patch',type=Path);evaluate.add_argument('output',type=Path)
    packet=sub.add_parser('review-packet');packet.add_argument('patches',type=Path);packet.add_argument('output',type=Path)
    labels=sub.add_parser('attach-labels');labels.add_argument('results',type=Path);labels.add_argument('mapping',type=Path);labels.add_argument('labels',type=Path);labels.add_argument('output',type=Path)
    collect=sub.add_parser('collect-patches');collect.add_argument('results',type=Path);collect.add_argument('output',type=Path)
    freezing=sub.add_parser('freeze');freezing.add_argument('manifest',type=Path);freezing.add_argument('config',type=Path);freezing.add_argument('pilot_results',type=Path);freezing.add_argument('output',type=Path)
    qp=sub.add_parser('quality-packet');qp.add_argument('candidates',type=Path);qp.add_argument('output',type=Path)
    qs=sub.add_parser('quality-score');qs.add_argument('predictions',type=Path);qs.add_argument('labels',type=Path);qs.add_argument('output',type=Path)
    args=parser.parse_args(argv)
    if args.command=='doctor':data=doctor()
    elif args.command=='manifest':
        from .experiments.manifest import create_manifest
        data=create_manifest(args.output,args.seed)
        data={'path':str(args.output),'manifest_hash':data['manifest_hash'],'catalog':data['eligible_catalog_count'],'counts':{k:len(v) for k,v in data['datasets'].items()}}
    elif args.command=='prepare':
        from .adapters.defects4j import prepare
        b,d=prepare(args.project,args.bug,args.workspace.resolve(),args.output.resolve(),args.checkout)
        data={'bug':b.bug_id,'dependency_status':d.status,'nodes':len(d.nodes),'expectations':len(b.expectations),'unknowns':d.unknowns}
    elif args.command=='generate':
        bundle=evidence_from_dict(json.loads(args.evidence.read_text()));dependency=DependencySlice(**json.loads(args.dependencies.read_text()))
        client=OpenAIClient(args.model)
        data=Pipeline(client,client,args.output,args.attempts).run(bundle,dependency)
    elif args.command=='analyze':
        from .experiments.analysis import load_records,paired_analysis
        records=load_records(args.results)
        if args.backend:records=[r for r in records if r['backend']==args.backend]
        data=paired_analysis(records,args.left,args.right,manifest=json.loads(args.manifest.read_text()) if args.manifest else None,config=json.loads(args.config.read_text()) if args.config else None,split=args.split);save(args.output,data)
    elif args.command=='evaluate':
        from .experiments.evaluator import evaluate_patch
        data=evaluate_patch(args.project,args.bug,args.patch.read_text(),args.output.resolve())
    elif args.command=='review-packet':
        from .experiments.review import create_packet
        data={'patches':len(create_packet(json.loads(args.patches.read_text()),args.output))}
    elif args.command=='attach-labels':
        import csv
        from .experiments.analysis import load_records
        from .experiments.review import attach_labels
        records=attach_labels(load_records(args.results),json.loads(args.mapping.read_text()),list(csv.DictReader(args.labels.open())))
        args.output.write_text(''.join(json.dumps(r)+'\n' for r in records));data={'records':len(records),'output':str(args.output)}
    elif args.command=='collect-patches':
        from .experiments.analysis import load_records
        patches=[]
        for r in load_records(args.results):
            path=args.results.parent/r['run_id']/'normalized-patches.json'
            if not path.is_file():continue
            for item in json.loads(path.read_text()):
                if item.get('evaluation',{}).get('plausible'):
                    patches.append({**item,**{k:r[k] for k in ('bug_id','backend','condition','repetition')}})
        save(args.output,patches);data={'plausible_candidates':len(patches),'output':str(args.output)}
    elif args.command=='freeze':
        from .experiments.freeze import freeze
        from .experiments.analysis import load_records
        data=freeze(json.loads(args.manifest.read_text()),json.loads(args.config.read_text()),load_records(args.pilot_results),args.output)
        data={k:v for k,v in data.items() if k!='source_snapshot'}
    elif args.command=='quality-packet':
        from .experiments.quality import packet
        data=packet(json.loads(args.candidates.read_text()),args.output)
    elif args.command=='quality-score':
        import csv
        from .experiments.quality import score
        data=score(json.loads(args.predictions.read_text()),list(csv.DictReader(args.labels.open())));save(args.output,data)
    else:
        from .experiments.runner import execute_jobs
        records=execute_jobs(json.loads(args.manifest.read_text()),json.loads(args.config.read_text()),args.output,args.split,args.limit,args.parallel)
        data={'completed_jobs':len(records),'output':str(args.output)}
    print(json.dumps(data,ensure_ascii=False,indent=2,default=str))


if __name__=='__main__':main()
