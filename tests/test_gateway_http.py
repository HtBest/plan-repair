from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

from formal_spec.experiments.gateway import budget_gateway
from formal_spec.llm import OpenAIClient


def test_http_gateway_for_modern_and_legacy_sdk(tmp_path,monkeypatch):
    calls=[]
    class Provider(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def do_POST(self):
            payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])));calls.append(payload)
            if self.path.endswith('/embeddings'):
                data={'object':'list','model':'embed-fixture','data':[{'object':'embedding','index':0,'embedding':[.1,.2,.3]}],'usage':{'prompt_tokens':3,'total_tokens':3}}
            else:
                count=payload.get('n',1)
                data={'id':'fixture','object':'chat.completion','created':0,'model':'fixture',
                    'choices':[{'index':i,'message':{'role':'assistant','content':'{}'},'finish_reason':'stop'} for i in range(count)],
                    'usage':{'prompt_tokens':10,'completion_tokens':2*count,'total_tokens':10+2*count}}
            body=json.dumps(data).encode()
            self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    server=ThreadingHTTPServer(('127.0.0.1',0),Provider);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setenv('OPENAI_API_KEY','fixture-key')
    remote='http://127.0.0.1:'+str(server.server_port)+'/v1'
    monkeypatch.setenv('OPENAI_API_BASE_URL',remote)
    try:
        with budget_gateway('fixture',20000,{'input':1,'output':2,'embedding':.1},.04,tmp_path/'ledger.json','embed-fixture') as (base,ledger):
            response=OpenAIClient('fixture',100,base_url=base).complete('system','prompt')
            assert response.content=='{}' and response.input_tokens==10
            from openai import OpenAI
            client=OpenAI(base_url=base,api_key='fixture-key')
            five=client.chat.completions.create(model='fixture',messages=[{'role':'user','content':'fixture'}],n=5,max_tokens=100)
            assert len(five.choices)==5
            embedding=client.embeddings.create(model='embed-fixture',input=['abc'])
            assert embedding.usage.prompt_tokens==3 and embedding.data[0].embedding==[.1,.2,.3]
            legacy=Path(__file__).resolve().parents[1]/'.venv-backends/bin/python'
            if legacy.is_file():
                env=dict(os.environ);env['OPENAI_API_BASE_URL']=base
                code='from formal_spec.llm import OpenAIClient; r=OpenAIClient("fixture",100).complete("system","prompt"); assert r.input_tokens==10'
                subprocess.run([str(legacy),'-c',code],cwd=Path(__file__).resolve().parents[1],env=env,check=True,timeout=20)
            assert ledger.exact and ledger.tokens==sum(r['actual_tokens'] for r in ledger.requests)
    finally:server.shutdown();server.server_close();thread.join(timeout=5)
    assert all(c['model'] in ('fixture','embed-fixture') for c in calls)


def test_provider_without_stop_sequences_keeps_react_parser_and_full_usage(tmp_path,monkeypatch):
    calls=[]
    class Provider(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def do_POST(self):
            payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(payload)
            assert 'stop' not in payload
            body=json.dumps({'choices':[{'message':{'role':'assistant','content':'Action: search\nAction Input: bug\nObservation: invented tool answer'},'finish_reason':'length'}],
                             'usage':{'prompt_tokens':10,'completion_tokens':20}}).encode()
            self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    server=ThreadingHTTPServer(('127.0.0.1',0),Provider)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setenv('OPENAI_API_KEY','fixture-key')
    import urllib.request
    try:
        provider={'base_url':'http://127.0.0.1:'+str(server.server_port)+'/v1','supports_stop_sequences':False}
        with budget_gateway('fixture',20000,{'input':1,'output':2},.04,tmp_path/'ledger.json',provider=provider) as (base,ledger):
            payload={'model':'fixture','messages':[{'role':'user','content':'fixture'}],'stop':['\nObservation'],'max_tokens':100}
            request=urllib.request.Request(base+'/chat/completions',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
            response=json.load(urllib.request.urlopen(request))
            assert response['choices'][0]['message']['content']=='Action: search\nAction Input: bug'
            assert response['choices'][0]['finish_reason']=='stop'
            assert response['usage']['completion_tokens']==20
            assert ledger.tokens==30 and ledger.requests[0]['local_stop_choices']==1
    finally:server.shutdown();server.server_close();thread.join(timeout=5)
    assert len(calls)==1
