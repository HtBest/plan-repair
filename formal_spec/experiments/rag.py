from contextlib import contextmanager
import os
from pathlib import Path
import signal
import socket
import subprocess
import time


@contextmanager
def service(root: Path,python: str,env: dict,directory: Path):
    corpus=env.get('REINFIX_RAG_CORPUS')
    if not corpus or not Path(corpus).is_file():raise ValueError('Set REINFIX_RAG_CORPUS to the original embedded_cause_97k.csv before ReInFix runs')
    backend=env.get('REINFIX_RETRIEVAL_BACKEND','embedding')
    if backend=='embedding':
        if not env.get('REINFIX_EMBEDDING_MODEL'):raise ValueError('Freeze and price the RAG embedding model before ReInFix runs')
    elif backend=='bm25':
        from .lexical import BM25Index
        index=BM25Index(Path(env['REINFIX_BM25_INDEX']),env['REINFIX_CORPUS_SHA256'])
        from ..pipeline import save
        save(directory/'retrieval-config.json',index.metadata)
    else:raise ValueError('Unknown retrieval backend')
    # The official CSV is 6.94 GB; its original literal_eval loader takes
    # several minutes. Preserve that loader and allow it to become ready.
    startup_timeout=float(env.get('REINFIX_RAG_STARTUP_TIMEOUT','900'))
    if not 1<=startup_timeout<=2400:raise ValueError('RAG startup timeout must be between 1 and 2400 seconds')
    with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    child_env=dict(env);child_env['REINFIX_RAG_PORT']=str(port)
    child_env['PYTHONPATH']=str(root)+os.pathsep+child_env.get('PYTHONPATH','')
    with (directory/'rag-server.txt').open('w') as log:
        process=subprocess.Popen([python,'-u',str(root/'src/rag_search_server.py')],cwd=root/'src',env=child_env,stdout=log,stderr=log,start_new_session=True)
        try:
            deadline=time.monotonic()+startup_timeout
            while time.monotonic()<deadline:
                if process.poll() is not None:raise RuntimeError('RAG server failed; inspect rag-server.txt')
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=1):break
                except OSError:time.sleep(.2)
            else:raise TimeoutError('RAG startup timeout')
            yield 'http://127.0.0.1:'+str(port)+'/search'
        finally:
            try:os.killpg(process.pid,signal.SIGTERM)
            except ProcessLookupError:pass
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:os.killpg(process.pid,signal.SIGKILL);process.wait()
