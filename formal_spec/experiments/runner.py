from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import uuid
import math
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from ..pipeline import save
from .gateway import budget_gateway
from ..process import run_process
from ..tools import ROOT
from .freeze import source_snapshot,config_digest


def job_plan(manifest,split,conditions=None,backends=None,repetitions=None):
    groups=conditions or manifest['conditions']
    for row_index,row in enumerate(manifest['datasets'][split]):
        for repetition in range(repetitions or manifest['repetitions']):
            for backend_index,backend in enumerate(backends or manifest['backends']):
                offset=(row_index+repetition+backend_index)%len(groups)
                for condition in groups[offset:]+groups[:offset]:
                    yield {**row,'backend':backend,'condition':condition,'repetition':repetition,'manifest_hash':manifest['manifest_hash']}


def unlimited(value):
    return value=='unlimited'


def execute_jobs(manifest,config,output: Path,split='pilot',limit=None,parallel=None):
    """Run explicit backend argv templates inside isolated worktrees.

    Configuration supplies reviewable commands, model prices and a per-job token
    cap. Before each launch reserve the maximum cost; never silently exceed cap.
    `budget_usd: "unlimited"` disables the monetary stop but every request is
    still priced and recorded. Actual usage must be supplied by the backend
    result file or cost is UNKNOWN. Jobs run in up to `max_parallel_jobs`
    isolated run directories; submission keeps the interleaved plan order.
    """
    model=config.get('model');budget=config.get('budget_usd')
    prices=config.get('prices_per_million') or {}
    token_cap=config.get('max_total_tokens_per_job')
    if not model or not (unlimited(budget) or isinstance(budget,(int,float)) and budget>0) or not token_cap:
        raise ValueError('Set model, positive or "unlimited" budget_usd and max_total_tokens_per_job before executing live jobs')
    workers=parallel if parallel is not None else config.get('max_parallel_jobs',1)
    if type(workers) is not int or workers<1:raise ValueError('max_parallel_jobs must be a positive integer')
    if not {'input','output'}<=set(prices) or set(prices)-{'input','output','embedding'} or any(not isinstance(x,(int,float)) or not math.isfinite(x) or x<0 for x in prices.values()):raise ValueError('Explicit input/output model prices are required')
    if config.get('embedding_model') and 'embedding' not in prices:raise ValueError('Embedding model requires a separate token price')
    retrieval=config.get('retrieval_backend','embedding')
    if retrieval not in ('embedding','bm25'):raise ValueError('Unknown retrieval backend')
    if retrieval=='bm25':
        if config.get('embedding_model'):raise ValueError('BM25 configuration must not request embeddings')
        from .lexical import BM25Index, sha256
        BM25Index(Path(config['bm25_index']),config['corpus_sha256'])
        if sha256(Path(config['bm25_index']))!=config.get('bm25_index_sha256'):raise ValueError('BM25 index checksum mismatch')
    max_cycles=config.get('repairagent_max_cycles',40)
    if type(max_cycles) is not int or not 1<=max_cycles<=40:raise ValueError('RepairAgent cycles must be an integer from 1 to 40')
    if not isinstance(token_cap,int) or token_cap<=0 or not (unlimited(budget) or math.isfinite(budget)):raise ValueError('Finite or "unlimited" budget and positive integer token cap are required')
    from ..adapters.dispatch import VALID_MODES
    groups=config.get('conditions',manifest['conditions']);backends=config.get('backends',manifest['backends']);repetitions=config.get('repetitions',manifest['repetitions'])
    if not groups or len(set(groups))!=len(groups) or set(groups)-VALID_MODES:raise ValueError('Invalid or duplicate conditions')
    if not backends or len(set(backends))!=len(backends) or set(backends)-{'repairagent','reinfix'}:raise ValueError('Invalid backend selection')
    if type(repetitions) is not int or repetitions<1:raise ValueError('Repetitions must be a positive integer')
    bug_ids=config.get('bug_ids')
    if bug_ids is not None and (not bug_ids or len(set(bug_ids))!=len(bug_ids) or set(bug_ids)-{r['bug_id'] for r in manifest['datasets'][split]}):raise ValueError('Mechanism subset must contain distinct IDs from the preselected split')
    if any(c.startswith('presentation_') for c in groups):
        registry=Path(config.get('replay_index',''))
        if not registry.is_file():raise ValueError('Presentation comparison requires replay_index containing accepted contract artifacts')
    reservation=token_cap*max(prices.values())/1_000_000
    available=math.inf if unlimited(budget) else float(budget)
    campaign=None
    if config.get('campaign_ledger'):
        from .campaign_budget import CampaignBudget
        provider=config.get('provider') or {}
        if not provider.get('base_url'):raise ValueError('Shared campaign requires an explicit provider endpoint')
        campaign=CampaignBudget(Path(config['campaign_ledger']),config.get('campaign_budget_usd'),provider['base_url'])
    if (config.get('provider') or {}).get('name')=='cleanai' and campaign is None:
        raise ValueError('CleanAI experiments require the shared campaign budget ledger')
    output.mkdir(parents=True,exist_ok=True)
    if any(output.iterdir()):raise ValueError('Use an empty output directory; refusing to overwrite or reset a previous run budget')
    results=[]
    snapshot=source_snapshot()
    if split!='development' and not all(row.get('synthetic') for row in manifest['datasets'][split]):
        from .freeze import verify_development_gate
        verify_development_gate(manifest,config,snapshot)
    save(output/'source-snapshot.json',snapshot)
    save(output/'run-config.json',config)
    if split=='formal':
        from .freeze import verify_freeze
        verify_freeze(manifest,config)
    jobs=(j for j in job_plan(manifest,split,groups,backends,repetitions) if bug_ids is None or j['bug_id'] in bug_ids)
    stop_reason='ALL_PLANNED_JOBS_ATTEMPTED'
    lock=threading.Lock();slots=threading.Semaphore(workers)
    state={'available':available}

    def run_job(job,directory,env,argv):
        try:run_one(job,directory,env,argv)
        finally:slots.release()

    def run_one(job,directory,env,argv):
        started=time.monotonic()
        ledger=None
        try:
            with budget_gateway(model,token_cap,prices,reservation,directory/'api-usage.json',config.get('embedding_model'),provider=config.get('provider'),campaign=campaign) as (base,ledger):
                env['OPENAI_API_BASE_URL']=base;env['OPENAI_API_BASE']=base;env['OPENAI_BASE_URL']=base;env['OPENAI_API_KEY']='project-local-gateway'
                proc=run_process(argv,cwd=directory,env=env,timeout=config.get('job_timeout_seconds',1800))
            (directory/'stdout.txt').write_text(proc.stdout);(directory/'stderr.txt').write_text(proc.stderr)
            record={**job,'exit_code':proc.returncode,'status':'completed' if proc.returncode==0 else 'failed','elapsed_seconds':time.monotonic()-started,'correctness':'uncertain','reserved_cost_usd':reservation,'actual_cost_usd':None}
            record['peak_tree_rss_kib_sampled']=proc.peak_tree_rss_kib_sampled;record['rss_sampling_seconds']=proc.rss_sampling_seconds
            result_path=directory/'backend-result.json'
            if result_path.is_file():
                record['backend_result']=json.loads(result_path.read_text())
                record['evaluations']=record['backend_result'].get('evaluations',[])
                record['plausible']=any(e.get('plausible') for e in record['evaluations'])
            elif proc.returncode!=0:
                record['status']='infrastructure_failure'
                record['error']='Backend exited before writing its result; inspect stdout/stderr'
        except subprocess.TimeoutExpired as exc:
            record={**job,'status':'timeout','elapsed_seconds':time.monotonic()-started,'correctness':'uncertain','reserved_cost_usd':reservation,'actual_cost_usd':None}
            record['peak_tree_rss_kib_sampled']=getattr(exc,'peak_tree_rss_kib_sampled',None)
            for name,data in (('stdout',exc.stdout),('stderr',exc.stderr)):
                (directory/(name+'.txt')).write_text(data.decode(errors='replace') if isinstance(data,bytes) else data or '')
        except Exception as exc:
            record={**job,'status':'infrastructure_failure','error':str(exc),'elapsed_seconds':time.monotonic()-started,'correctness':'uncertain','reserved_cost_usd':reservation,'actual_cost_usd':None}
        if ledger is not None:
            record['actual_cost_usd']=ledger.cost if ledger.exact else None
            record['accounted_cost_usd']=ledger.cost
            record['accounted_tokens']=ledger.tokens
            record['cost_status']='USAGE_PRICED' if ledger.exact else 'RESERVED_UPPER_BOUND'
            record['cost_method']='Reported usage times configured rates; cache discounts not modeled'
            record['chat_requests']=sum(r['kind']=='chat' and r['status']==200 for r in ledger.requests)
            record['embedding_requests']=sum(r['kind']=='embedding' and r['status']==200 for r in ledger.requests)
        save(directory/'result.json',record)
        with lock:
            state['available']+=max(0,reservation-ledger.cost) if ledger is not None else reservation
            results.append(record)
            with (output/'results.jsonl').open('a') as handle:handle.write(json.dumps(record)+'\n')

    pool=ThreadPoolExecutor(max_workers=workers)
    try:
        for number,job in enumerate(jobs):
            if limit is not None and number>=limit:stop_reason='EXPLICIT_JOB_LIMIT';break
            slots.acquire()
            with lock:
                if state['available']<reservation:
                    slots.release();stop_reason='INSUFFICIENT_BUDGET_FOR_NEXT_JOB_RESERVATION';break
                state['available']-=reservation
            template=(config.get('commands') or {}).get(job['backend'])
            if not template:raise ValueError('Missing command argv template for '+job['backend'])
            directory=output/(job['bug_id']+'-'+job['backend']+'-'+job['condition']+'-'+str(job['repetition'])+'-'+uuid.uuid4().hex[:8])
            directory.mkdir(exist_ok=False)
            job.update(model=model,config_hash=config_digest(config),source_digest=snapshot['sha256'],run_id=directory.name)
            save(directory/'job.json',job)
            context={**job,'run_dir':str(directory.resolve()),'result_file':str((directory/'backend-result.json').resolve())}
            argv=[arg.format(**context) for arg in template]
            if argv[0]=='python':argv[0]=sys.executable
            env=dict(os.environ);env['FORMAL_SPEC_MODE']=job['condition'];env['FORMAL_SPEC_OUTPUT']=str(directory/'spec');env['FORMAL_SPEC_RESULT_FILE']=context['result_file'];env['FORMAL_SPEC_MAX_TOTAL_TOKENS']=str(token_cap)
            env['PYTHONPATH']=str(ROOT)+os.pathsep+env.get('PYTHONPATH','')
            env['FORMAL_SPEC_SOURCE_DIGEST']=snapshot['sha256']
            env['FORMAL_SPEC_BUDGET_MODEL']=model
            env['FORMAL_SPEC_MAX_CYCLES']=str(max_cycles)
            env['FORMAL_SPEC_MAX_COMPLETIONS_PER_REQUEST']=str((config.get('provider') or {}).get('max_completions_per_request',5))
            env['FORMAL_SPEC_INPUT_PRICE']=str(prices['input']);env['FORMAL_SPEC_OUTPUT_PRICE']=str(prices['output'])
            env['FORMAL_SPEC_API_TIMEOUT']=str((config.get('provider') or {}).get('request_timeout_seconds',180)+60)
            if config.get('embedding_model'):env['REINFIX_EMBEDDING_MODEL']=config['embedding_model']
            if config.get('rag_corpus'):env['REINFIX_RAG_CORPUS']=str(Path(config['rag_corpus']).resolve())
            env['REINFIX_RETRIEVAL_BACKEND']=retrieval
            if retrieval=='bm25':
                env['REINFIX_BM25_INDEX']=str(Path(config['bm25_index']).resolve())
                env['REINFIX_CORPUS_SHA256']=config['corpus_sha256']
                env['REINFIX_RETRIEVAL_TRACE']=str(directory.resolve()/'retrieval-queries.jsonl')
            if job['condition'].startswith('presentation_'):
                registry=Path(config['replay_index']).resolve()
                env['FORMAL_SPEC_REPLAY_INDEX']=str(registry)
                job['replay_index_hash']=hashlib.sha256(registry.read_bytes()).hexdigest()
            # The command manages its checkout under run_dir; gateway, Joern and
            # RAG services bind ephemeral ports, so concurrent jobs stay isolated.
            pool.submit(run_job,job,directory,env,argv)
    except BaseException as exc:
        stop_reason='INTERRUPTED: '+type(exc).__name__+(': '+str(exc) if str(exc) else '')
        raise
    finally:
        pool.shutdown(wait=True)
        finite=math.isfinite(state['available'])
        spent=sum(r.get('accounted_cost_usd') or 0 for r in results)
        save(output/'run-summary.json',{'attempted_jobs':len(results),'stop_reason':stop_reason,'budget_usd':budget,
                                      'accounted_cost_usd':spent,'remaining_budget_usd':state['available'] if finite else None,
                                      'max_parallel_jobs':workers,
                                      'campaign':campaign.summary() if campaign else None,
                                      'per_job_reservation_usd':reservation,'manifest_hash':manifest['manifest_hash'],'config_hash':config_digest(config)})
    return results
