"""Project-local OpenAI-compatible gateway enforcing a shared per-run budget.

Reserve a conservative UTF-8 byte bound plus the requested output cap before
forwarding each request. Reconcile reservations with provider-reported usage.
Refuse unsupported streaming and model changes so accounting stays explicit.
"""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from threading import Lock,Thread
import urllib.error
import urllib.request

from ..pipeline import save


def normalize_provider_payload(payload,provider,kind):
    """Map legacy SDK caps to the provider's reasoning-token cap before reserving."""
    if provider and provider.get('name')=='cleanai':
        if payload.get('service_tier')=='standard':payload.pop('service_tier')
        if kind=='chat':
            if 'max_tokens' in payload and 'max_completion_tokens' in payload:
                if payload['max_tokens']!=payload['max_completion_tokens']:
                    raise ValueError('Conflicting output token caps')
            cap=payload.pop('max_tokens',payload.get('max_completion_tokens',3000))
            payload['max_completion_tokens']=cap
        if kind=='embedding' and provider.get('supports_embeddings') is False:
            raise ValueError('Configured provider supports LLM requests only')
    return payload


def take_local_stops(payload, provider, kind):
    """Emulate stop strings for providers that reject the request parameter."""
    if kind != 'chat' or (provider or {}).get('supports_stop_sequences', True):
        return []
    stops = payload.pop('stop', None)
    if stops is None:
        return []
    if isinstance(stops, str):
        stops = [stops]
    if not isinstance(stops, list) or not 1 <= len(stops) <= 4 or any(not isinstance(s, str) or not s for s in stops):
        raise ValueError('Stop must contain one to four nonempty strings')
    return stops


def apply_local_stops(response, stops):
    """Keep actual provider usage; only trim text delivered to the native parser."""
    trimmed = 0
    for choice in response.get('choices', []) if stops else []:
        message = choice.get('message', {})
        content = message.get('content')
        if not isinstance(content, str):
            continue
        positions = [content.find(s) for s in stops if s in content]
        if positions:
            message['content'] = content[:min(positions)]
            choice['finish_reason'] = 'stop'
            trimmed += 1
    return trimmed


class Ledger:
    def __init__(self,model: str,token_cap: int,prices: dict,budget: float,path: Path,embedding_model: str | None=None,campaign=None,output_reservation_floor: int=0):
        self.model=model;self.token_cap=token_cap;self.prices=prices;self.budget=budget;self.path=path
        self.tokens=0;self.cost=0.;self.requests=[];self.lock=Lock()
        self.pending={};self.sequence=0
        self.embedding_model=embedding_model
        self.campaign=campaign
        if type(output_reservation_floor) is not int or output_reservation_floor<0:raise ValueError('Invalid provider output reservation floor')
        self.output_reservation_floor=output_reservation_floor

    def reserve(self,payload: dict,kind='chat'):
        model=self.embedding_model if kind=='embedding' else self.model
        if not model or payload.get('model')!=model:raise ValueError('Request model differs from frozen run model')
        if payload.get('stream'):raise ValueError('Streaming is not supported by the experiment budget gateway')
        if payload.get('service_tier','standard')!='standard':raise ValueError('Only the frozen standard service tier is supported')
        completions=payload.get('n',1)
        if type(completions) is not int or not 1<=completions<=8:raise ValueError('Completion count must be an integer from 1 to 8')
        if kind=='chat' and any(not isinstance(m.get('content',''),(str,type(None))) for m in payload.get('messages',[])):
            raise ValueError('Only text chat requests have a supported token bound')
        # Tool definitions and assistant tool calls are plain JSON text and are
        # covered by the serialized-payload byte bound below.
        if kind=='chat' and payload.get('tools') is not None and not isinstance(payload['tools'],list):raise ValueError('tools must be a list')
        limit=0 if kind=='embedding' else payload.get('max_completion_tokens',payload.get('max_tokens',3000))
        if limit is None:limit=3000
        if kind!='embedding':
            if type(limit) is not int or limit<=0:raise ValueError('Output token cap must be a positive integer')
            payload['max_completion_tokens' if 'max_completion_tokens' in payload else 'max_tokens']=limit
        input_bound=len(json.dumps(payload,ensure_ascii=False).encode('utf-8'))+1024
        output_bound=0 if kind=='embedding' else max(limit,self.output_reservation_floor)*completions
        token_bound=input_bound+output_bound
        input_price=self.prices['embedding'] if kind=='embedding' else self.prices['input']
        cost_bound=(input_bound*input_price+output_bound*self.prices['output'])/1_000_000
        with self.lock:
            if self.tokens+token_bound>self.token_cap or self.cost+cost_bound>self.budget:
                raise ValueError('Per-run token or monetary budget exhausted before next API call')
            campaign_id=self.campaign.reserve(cost_bound,self.path) if self.campaign else None
            self.tokens+=token_bound;self.cost+=cost_bound
            self.sequence+=1;request_id=self.sequence
            self.pending[request_id]={'kind':kind,'reserved_tokens':token_bound,'reserved_cost_usd':cost_bound,'campaign_id':campaign_id,
                                      'requested_output_tokens':limit*completions,'reserved_output_tokens':output_bound}
            self.persist()
        return token_bound,cost_bound,request_id

    def persist(self):
        save(self.path,{'model':self.model,'embedding_model':self.embedding_model,'accounted_tokens':self.tokens,'accounted_cost_usd':self.cost,'requests':self.requests,'pending':self.pending})

    def reconcile(self,reservation,response,status,kind='chat',local_stop_choices=0):
        tokens,cost,request_id=reservation
        usage=response.get('usage') if isinstance(response,dict) else None
        with self.lock:
            if request_id not in self.pending:raise ValueError('Unknown or already reconciled reservation')
            valid=isinstance(usage,dict) and type(usage.get('prompt_tokens')) is int and usage['prompt_tokens']>=0 and (kind=='embedding' or type(usage.get('completion_tokens')) is int and usage['completion_tokens']>=0)
            if valid:
                actual_tokens=usage['prompt_tokens']+usage.get('completion_tokens',0)
                input_price=self.prices['embedding'] if kind=='embedding' else self.prices['input']
                actual_cost=(usage['prompt_tokens']*input_price+usage.get('completion_tokens',0)*self.prices['output'])/1_000_000
                self.tokens+=actual_tokens-tokens;self.cost+=actual_cost-cost
            elif status in (400,401,403,404,429):
                self.tokens-=tokens;self.cost-=cost
                actual_tokens=0;actual_cost=0.
            else:
                actual_tokens=None;actual_cost=None  # keep full reservation if usage is missing
            pending=self.pending.pop(request_id)
            if self.campaign:self.campaign.reconcile(pending['campaign_id'],actual_cost)
            self.requests.append({'request_id':request_id,'campaign_id':pending['campaign_id'],'kind':kind,'status':status,'usage':usage,'actual_tokens':actual_tokens,'actual_cost_usd':actual_cost,'reserved_tokens':tokens,'reserved_cost_usd':cost,'bound_exceeded':actual_tokens is not None and (actual_tokens>tokens or actual_cost>cost),
                                  'requested_output_tokens':pending['requested_output_tokens'],'reserved_output_tokens':pending['reserved_output_tokens'],
                                  'requested_output_cap_exceeded':valid and usage.get('completion_tokens',0)>pending['requested_output_tokens'],
                                  'local_stop_choices':local_stop_choices})
            self.persist()

    @property
    def exact(self):
        return not self.pending and all(r['actual_cost_usd'] is not None for r in self.requests)


@contextmanager
def budget_gateway(model: str,token_cap: int,prices: dict,budget: float,path: Path,embedding_model: str | None=None,*,provider: dict | None=None,campaign=None):
    remote=(provider or {}).get('base_url') or os.environ.get('OPENAI_API_BASE_URL') or os.environ.get('OPENAI_API_BASE') or os.environ.get('OPENAI_BASE_URL') or 'https://api.openai.com/v1'
    key_env=(provider or {}).get('api_key_env','OPENAI_API_KEY')
    if provider and provider.get('name')=='cleanai' and remote!='https://api.cleanai.vip/v1':raise ValueError('CleanAI experiments must use the verified CleanAI API endpoint')
    key=os.environ.get(key_env)
    if not key:raise ValueError(key_env+' is not configured')
    upstream_timeout=(provider or {}).get('request_timeout_seconds',180)
    if type(upstream_timeout) not in (int,float) or not 1<=upstream_timeout<=600:raise ValueError('Provider timeout must be between 1 and 600 seconds')
    ledger=Ledger(model,token_cap,prices,budget,path,embedding_model,campaign,(provider or {}).get('output_reservation_floor',0))
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def respond(self,status,data):
            self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def do_POST(self):
            if self.path not in ('/v1/chat/completions','/chat/completions','/v1/embeddings','/embeddings'):
                self.respond(400,json.dumps({'error':{'message':'Unsupported endpoint'}}).encode());return
            try:
                payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                # CleanAI bills the omitted tier as standard; its compatibility
                # endpoint rejects the literal value "standard" for this model.
                kind='embedding' if self.path.endswith('/embeddings') else 'chat'
                stops=take_local_stops(payload,provider,kind)
                normalize_provider_payload(payload,provider,kind)
                reservation=ledger.reserve(payload,kind)
            except Exception as exc:
                self.respond(429,json.dumps({'error':{'message':str(exc),'type':'budget_exhausted'}}).encode());return
            request=urllib.request.Request(remote.rstrip('/')+('/embeddings' if kind=='embedding' else '/chat/completions'),data=json.dumps(payload).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},method='POST')
            try:
                with urllib.request.urlopen(request,timeout=upstream_timeout) as result:status=result.status;body=result.read()
            except urllib.error.HTTPError as exc:status=exc.code;body=exc.read()
            except Exception as exc:status=502;body=json.dumps({'error':{'message':str(exc)}}).encode()
            try:parsed=json.loads(body)
            except Exception:parsed={}
            trimmed=apply_local_stops(parsed,stops) if status==200 else 0
            if trimmed:body=json.dumps(parsed).encode()
            ledger.reconcile(reservation,parsed,status,kind,trimmed)
            self.respond(status,body)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    server.daemon_threads=False  # Drain in-flight reservations before final accounting.
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    try:yield 'http://127.0.0.1:'+str(server.server_port)+'/v1',ledger
    finally:server.shutdown();server.server_close();thread.join(timeout=5)
