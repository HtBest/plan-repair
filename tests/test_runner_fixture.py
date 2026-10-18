"""Controlled HTTP/subprocess harness verification; no live repair result."""
import json
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from threading import Thread

import pytest

from formal_spec.experiments.runner import execute_jobs
from formal_spec.experiments.analysis import paired_analysis


def test_runner_accounts_subprocess_calls_and_preserves_synthetic_scope(tmp_path,monkeypatch):
    class Provider(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def do_POST(self):
            payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            assert payload['model']=='fixture' and payload.get('max_tokens',payload.get('max_completion_tokens'))==20
            body=json.dumps({'id':'fixture','object':'chat.completion','created':0,'model':'fixture',
                             'choices':[{'index':0,'message':{'role':'assistant','content':'{}'},'finish_reason':'stop'}],
                             'usage':{'prompt_tokens':4,'completion_tokens':2,'total_tokens':6}}).encode()
            self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    server=ThreadingHTTPServer(('127.0.0.1',0),Provider);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setenv('OPENAI_API_KEY','fixture-provider-key')
    monkeypatch.setenv('OPENAI_API_BASE_URL','http://127.0.0.1:'+str(server.server_port)+'/v1')
    manifest={'manifest_hash':'fixture','datasets':{'pilot':[{'bug_id':'fixture','synthetic':True}]},
              'conditions':['baseline','natural'],'backends':['repairagent'],'repetitions':1}
    code='from formal_spec.llm import OpenAIClient; from pathlib import Path; import json; r=OpenAIClient("fixture",20).complete("s","p"); Path("{result_file}").write_text(json.dumps(dict(evaluations=[],scope="synthetic fixture")))'
    config={'model':'fixture','budget_usd':.05,'max_total_tokens_per_job':4000,'prices_per_million':{'input':1,'output':2},
            'commands':{'repairagent':['python','-c',code]},'job_timeout_seconds':20}
    output=tmp_path/'run'
    try:records=execute_jobs(manifest,config,output)
    finally:server.shutdown();server.server_close();thread.join(timeout=5)
    assert len(records)==2 and all(r['synthetic'] and r['status']=='completed' and r['chat_requests']==1 for r in records)
    assert all(r['actual_cost_usd']==pytest.approx(.000008) and r['accounted_tokens']==6 for r in records)
    assert all(r['peak_tree_rss_kib_sampled']>0 for r in records)
    summary=json.loads((output/'run-summary.json').read_text())
    assert summary['stop_reason']=='ALL_PLANNED_JOBS_ATTEMPTED' and summary['accounted_cost_usd']==pytest.approx(.000016)
    with pytest.raises(ValueError,match='Synthetic'):paired_analysis(records,'baseline','natural')
    with pytest.raises(ValueError,match='empty output'):execute_jobs(manifest,config,output)


def test_parallel_runner_with_unlimited_budget_overlaps_jobs(tmp_path,monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY','fixture-provider-key')
    manifest={'manifest_hash':'fixture','datasets':{'pilot':[{'bug_id':'fixture','synthetic':True}]},
              'conditions':['baseline','natural','natural_dependencies'],'backends':['repairagent'],'repetitions':1}
    code='import json,time; from pathlib import Path; a=time.time(); time.sleep(1.5); Path("{result_file}").write_text(json.dumps(dict(evaluations=[],window=[a,time.time()])))'
    config={'model':'fixture','budget_usd':'unlimited','max_total_tokens_per_job':4000,'prices_per_million':{'input':1,'output':2},
            'commands':{'repairagent':['python','-c',code]},'job_timeout_seconds':20,'max_parallel_jobs':3}
    records=execute_jobs(manifest,config,tmp_path/'run')
    assert len(records)==3 and all(r['status']=='completed' for r in records)
    windows=sorted(r['backend_result']['window'] for r in records)
    assert windows[-1][0]<windows[0][1]  # all three ran concurrently
    lines=(tmp_path/'run'/'results.jsonl').read_text().splitlines()
    assert len(lines)==3 and all(json.loads(line)['run_id'] for line in lines)
    summary=json.loads((tmp_path/'run'/'run-summary.json').read_text())
    assert summary['budget_usd']=='unlimited' and summary['remaining_budget_usd'] is None and summary['max_parallel_jobs']==3
