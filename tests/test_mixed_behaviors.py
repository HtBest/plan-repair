from pathlib import Path

import pytest

from formal_spec.models import Behavior, Clause, FormalSpecBundle, EvidenceBundle, Evidence, TestExpectation, DependencySlice, Status
from formal_spec.rendering import jml_contract, natural_behavior
from formal_spec.validation.checker import validate


def controlled_review(spec, *_):
    return {'checks': [{'clause_id':c.id,'status':'PASS'} for b in spec.behaviors for c in b.clauses]}


@pytest.mark.integration
@pytest.mark.parametrize('mutation', ['none','subtype','forbidden_exception','wrong_return','wrong_exception_condition','normal_only'])
def test_normal_or_io_exception_preserves_all_test_outcomes(tmp_path, mutation):
    source=tmp_path/'Read.java'
    source.write_text('''import java.io.IOException;
class Read { static int read(int x) throws IOException { return -100; } }''')
    method='Read.read(int)'
    normal=TestExpectation('normal',method,{'x':2},expected=3)
    exceptional=TestExpectation('io',method,{'x':-1},expected_exception='java.io.IOException')
    clauses=[Clause('post','ensures',r'\result == x + 1',['doc'],'return'),
             Clause('io','signals','x < 0',['doc'],'io','java.io.IOException')]
    kind='behavior'
    if mutation=='subtype':exceptional.expected_exception='java.io.FileNotFoundException'
    if mutation=='forbidden_exception':exceptional.expected_exception='java.lang.NullPointerException'
    if mutation=='wrong_return':clauses[0].expression=r'\result == x + 2'
    if mutation=='wrong_exception_condition':clauses[1].expression='x > 0'
    if mutation=='normal_only':kind='normal_behavior';clauses=clauses[:1]
    spec=FormalSpecBundle([Behavior('b',method,kind,clauses)],['return'] if kind=='normal_behavior' else ['return','io'])
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],[method],
                          [Evidence('doc','javadoc','On normal return gives x+1. May throw IOException only for negative x.')],
                          [normal,exceptional])
    report=validate(spec,bundle,DependencySlice({},status='PASS'),tmp_path/'validation',controlled_review,skip_runtime=True)
    if mutation in ('none','subtype'):
        assert report.accepted,[(c.check,c.status,c.reason) for c in report.checks if c.status in (Status.FAIL,Status.UNKNOWN)]
    else:
        assert not report.accepted
        assert any(c.check=='test_expectation' and c.status==Status.FAIL for c in report.checks)


def test_mixed_schema_and_rendering_restrict_exceptions_without_forcing_one():
    raw={'required_requirements':['return','io'], 'behaviors':[{
        'id':'b','method':'Read.read(int)','kind':'behavior','clauses':[
        {'id':'normal','kind':'ensures','expression':r'\result >= 0','evidence_ids':['doc'],'requirement_id':'return'},
        {'id':'io','kind':'signals','expression':'true','exception_type':'java.io.IOException','evidence_ids':['doc'],'requirement_id':'io'}]}]}
    behavior=FormalSpecBundle.from_dict(raw).behaviors[0]
    assert 'signals_only java.io.IOException;' in jml_contract([behavior])
    natural=natural_behavior(behavior)
    assert 'Normal return is permitted' in natural and 'must terminate normally' not in natural
    raw['behaviors'][0]['clauses']=raw['behaviors'][0]['clauses'][:1]
    with pytest.raises(ValueError,match='needs ensures and signals'):
        FormalSpecBundle.from_dict(raw)
