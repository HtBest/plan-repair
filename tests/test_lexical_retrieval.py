import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from formal_spec.experiments.lexical import build_index, BM25Index
from formal_spec.experiments.gateway import normalize_provider_payload, Ledger


def test_bm25_original_fields_headers_query_syntax_and_provenance(tmp_path):
    corpus=tmp_path/'official.csv'
    columns=['BuggyCode','FixedCode','RootCause','combined','ada_embedding']
    with corpus.open('w',newline='') as handle:
        w=csv.writer(handle);w.writerow(columns)
        w.writerow(['bad-null','secretfix','missing null guard','null guard missing', '[1,0,0]'])
        w.writerow(columns)
        w.writerow(['bad-loop','loopfix','iteration boundary','iteration boundary offbyone', '[0,1,0]'])
    checksum=hashlib.sha256(corpus.read_bytes()).hexdigest()
    index=tmp_path/'retrieval.sqlite3'
    meta=build_index(corpus,index,checksum)
    assert meta['rows']==2 and meta['repeated_headers_skipped']==1
    service=BM25Index(index,checksum)
    found=service.search('null guard',1)
    assert found[0]['buggy_code']=='bad-null' and found[0]['fixed_code']=='secretfix'
    assert 'similarity' not in found[0] and found[0]['cosine_threshold_applied'] is False
    assert service.search('secretfix')==[]  # FixedCode is returned but not indexed.
    assert service.search('" OR null --')==service.search('OR null')
    assert hashlib.sha256(corpus.read_bytes()).hexdigest()==checksum
    with pytest.raises(ValueError,match='checksum mismatch'):BM25Index(index,'wrong')
    with pytest.raises(ValueError):service.search('null',0)
    with pytest.raises(ValueError):service.search(None)
    with pytest.raises(FileExistsError):build_index(corpus,index,checksum)
    with pytest.raises(ValueError,match='checksum'):build_index(corpus,tmp_path/'wrong.sqlite3','wrong')


def test_cleanai_legacy_output_caps_are_normalized_before_reservation():
    provider={'name':'cleanai','supports_embeddings':False}
    payload={'model':'model','max_tokens':20,'service_tier':'standard'}
    assert normalize_provider_payload(payload,provider,'chat')=={'model':'model','max_completion_tokens':20}
    with pytest.raises(ValueError,match='Conflicting'):
        normalize_provider_payload({'max_tokens':10,'max_completion_tokens':20},provider,'chat')
    with pytest.raises(ValueError,match='LLM requests only'):
        normalize_provider_payload({'model':'embed'},provider,'embedding')


def test_unreliable_cap_reserves_full_model_output_before_forwarding(tmp_path):
    ledger=Ledger('model',350000,{'input':1.25,'output':5},1.75,tmp_path/'ledger.json',output_reservation_floor=128000)
    reservation=ledger.reserve({'model':'model','max_completion_tokens':8,'messages':[]})
    assert reservation[0]>=128000 and reservation[1]>=0.64
    ledger.reconcile(reservation,{'usage':{'prompt_tokens':26,'completion_tokens':678}},200)
    assert ledger.exact and ledger.requests[-1]['requested_output_cap_exceeded']
    assert not ledger.requests[-1]['bound_exceeded']
    assert ledger.cost==pytest.approx((26*1.25+678*5)/1e6)


def test_native_bm25_endpoint_needs_no_embedding_client(tmp_path):
    root=Path(__file__).resolve().parents[1]
    python=root/'.venv-reinfix/bin/python'
    if not python.exists():pytest.skip('Native ReInFix environment missing')
    corpus=tmp_path/'native.csv'
    with corpus.open('w',newline='') as handle:
        writer=csv.writer(handle)
        writer.writerow(['BuggyCode','FixedCode','RootCause','combined','ada_embedding'])
        writer.writerow(['bug','fix','null guard','null guard','[1,0,0]'])
    checksum=hashlib.sha256(corpus.read_bytes()).hexdigest()
    index=tmp_path/'index.sqlite3';build_index(corpus,index,checksum)
    env={**os.environ,'PYTHONPATH':str(root/'ReInFix')+os.pathsep+str(root),
         'OPENAI_API_KEY':'','REINFIX_RETRIEVAL_BACKEND':'bm25',
         'REINFIX_BM25_INDEX':str(index),'REINFIX_CORPUS_SHA256':checksum,
         'REINFIX_RAG_CORPUS':str(corpus)}
    script='''import src.rag_search_server as r
assert r.client is None and r.df is None
with r.app.test_client() as c:
 x=c.post('/search',json={'query':'null guard','n':1,'threshold':0.6})
 assert x.status_code==200 and x.get_json()[0]['fixed_code']=='fix'
 assert x.get_json()[0]['cosine_threshold_applied'] is False
 assert c.post('/search',json={'query':'null','n':0}).status_code==400
print('PASS: local BM25 endpoint without any embedding client')
'''
    proc=subprocess.run([str(python),'-c',script],env=env,capture_output=True,text=True,timeout=30)
    assert proc.returncode==0,proc.stdout+'\n'+proc.stderr
