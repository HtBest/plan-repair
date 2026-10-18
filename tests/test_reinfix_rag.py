"""Native ReInFix loader/retrieval regression with no provider requests."""
import csv
import json
import os
from pathlib import Path
import subprocess
import pytest

ROOT=Path(__file__).resolve().parents[1]


def test_native_rag_preserves_vectors_headers_and_gc_state(tmp_path):
    python=ROOT/'.venv-reinfix/bin/python'
    if not python.is_file():pytest.skip('ReInFix native environment is not installed')
    corpus=tmp_path/'original.csv'
    fields=['BuggyCode','FixedCode','RootCause','combined','ada_embedding']
    with corpus.open('w',newline='') as source:
        writer=csv.DictWriter(source,fieldnames=fields);writer.writeheader()
        writer.writerow(dict(zip(fields,['bug','fix','cause','combined',json.dumps([1.,0.,0.])])))
        writer.writerow({field:field for field in fields})
    script=tmp_path/'verify.py'
    script.write_text('''import ast,gc,shutil,sys
from pathlib import Path
import src.rag_search_server as rag
assert gc.isenabled()
assert len(rag.df)==1
assert rag.df.iloc[0]['ada_embedding']==ast.literal_eval('[1.0,0.0,0.0]')
rag.get_embedding=lambda *args,**kwargs: [1.,0.,0.]
with rag.app.test_client() as client:
 response=client.post('/search',json={'query':'controlled','n':1,'threshold':0.9})
 assert response.status_code==200
 assert response.get_json()[0]['buggy_code']=='bug'
 assert abs(response.get_json()[0]['similarity']-1)<1e-12
original=Path(sys.argv[1]);disabled=original.with_name('disabled.csv')
shutil.copyfile(original,disabled)
gc.disable()
try:
 assert len(rag.load_data(str(disabled)))==1
 assert not gc.isenabled()
finally:gc.enable()
failed=original.with_name('failed.csv');shutil.copyfile(original,failed)
previous=rag.pd.Series.apply
def failing_apply(*args,**kwargs):raise RuntimeError('controlled pandas failure')
rag.pd.Series.apply=failing_apply
try:
 try:rag.load_data(str(failed))
 except RuntimeError:pass
 else:raise AssertionError('Expected loader error')
 assert gc.isenabled()
finally:rag.pd.Series.apply=previous
print('PASS: native loader, repeated headers, exact vectors, retrieval and GC restoration')
''')
    env={**os.environ,'PYTHONPATH':str(ROOT/'ReInFix'),'OPENAI_API_KEY':'controlled-no-provider-request',
         'OPENAI_BASE_URL':'http://127.0.0.1:1/v1','REINFIX_RAG_CORPUS':str(corpus),
         'REINFIX_EMBEDDING_MODEL':'text-embedding-3-large'}
    result=subprocess.run([str(python),str(script),str(corpus)],env=env,capture_output=True,text=True,timeout=45)
    assert result.returncode==0,result.stdout+'\n'+result.stderr
