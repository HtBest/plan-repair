import pytest

from formal_spec.experiments.analysis import paired_analysis,holm
from formal_spec.experiments.runner import execute_jobs


def test_pairing_clusters_repeats_and_counts_failures():
    records=[]
    for bug,formal,natural in [('A',1,0),('B',0,1),('C',1,0)]:
        for condition,value in [('formal',formal),('natural',natural)]:
            for rep in range(3):records.append({'bug_id':bug,'backend':'repairagent','condition':condition,'repetition':rep,'correctness':'correct' if value else 'incorrect'})
    result=paired_analysis(records,bootstrap_samples=1000)
    assert result['paired_bugs']==3
    assert result['difference']==pytest.approx(1/3)
    assert result['any_correct_wins']==2 and result['any_correct_losses']==1


def test_incomplete_pairs_and_synthetic_effectiveness_rejected():
    row={'bug_id':'A','backend':'x','condition':'formal','repetition':0}
    with pytest.raises(ValueError):paired_analysis([row])
    with pytest.raises(ValueError):paired_analysis([{**row,'synthetic':True}])


def test_multiple_comparison_correction():
    assert holm({'a':.01,'b':.04,'c':.2})=={'a':.03,'b':.08,'c':.2}


def test_live_runner_requires_concrete_budget(tmp_path):
    with pytest.raises(ValueError):execute_jobs({}, {}, tmp_path)
