import json
from pathlib import Path
import subprocess
import sys
import pytest

from formal_spec.experiments.gateway import Ledger
from formal_spec.experiments.runner import execute_jobs
from formal_spec.experiments.analysis import paired_analysis
from formal_spec.process import run_process


def test_ledger_reservation_and_usage(tmp_path):
    ledger=Ledger('frozen',10000,{'input':1,'output':2},.02,tmp_path/'ledger.json')
    reservation=ledger.reserve({'model':'frozen','messages':[],'max_tokens':100})
    ledger.reconcile(reservation,{'usage':{'prompt_tokens':30,'completion_tokens':20}},200)
    assert ledger.tokens==50 and ledger.cost==pytest.approx(.00007) and ledger.exact
    reservation=ledger.reserve({'model':'frozen','messages':[],'max_tokens':100})
    ledger.reconcile(reservation,{},502)
    assert not ledger.exact and ledger.tokens>50
    assert json.loads((tmp_path/'ledger.json').read_text())['requests'][1]['actual_cost_usd'] is None


def test_gateway_rejects_unaccounted_usage(tmp_path):
    ledger=Ledger('frozen',2000,{'input':1,'output':2},.001,tmp_path/'ledger.json')
    for changes in ({'model':'other'},{'stream':True},{'n':9},{'n':0},{'max_tokens':10000}):
        with pytest.raises(ValueError):ledger.reserve({'model':'frozen','messages':[],'max_tokens':100,**changes})
    assert ledger.tokens==0


def test_missing_prices_and_mixed_backends(tmp_path):
    with pytest.raises(ValueError,match='prices'):
        execute_jobs({}, {'model':'frozen','budget_usd':1,'max_total_tokens_per_job':1000,'prices_per_million':{'input':None,'output':None}},tmp_path)
    with pytest.raises(ValueError,match='separately'):
        paired_analysis([{'backend':b,'condition':'formal'} for b in ('repairagent','reinfix')])


def test_timeout_stops_descendants(tmp_path):
    child=tmp_path/'late.txt'
    code='import subprocess,time,sys; subprocess.Popen([sys.executable,"-c",'+repr('import time; from pathlib import Path; time.sleep(1); Path('+repr(str(child))+').write_text("leaked")')+'],start_new_session=True); time.sleep(10)'
    with pytest.raises(subprocess.TimeoutExpired):run_process([sys.executable,'-c',code],cwd=tmp_path,timeout=.2)
    # A bounded verification subprocess waits beyond the child's scheduled write.
    run_process([sys.executable,'-c','import time; time.sleep(1.2)'],cwd=tmp_path,timeout=3)
    assert not child.exists()
