import json
from pathlib import Path
import subprocess

import pytest

from formal_spec.models import *
from formal_spec.source import SourceIndex
from formal_spec.validation.expressions import parse, evaluate, UnknownValue
from formal_spec.validation.checker import validate,openjml_check
from formal_spec.pipeline import Pipeline
from formal_spec.llm import Response

ROOT=Path(__file__).resolve().parents[1]
FIXTURE=ROOT/'tests/fixtures/java'


@pytest.fixture
def setup(tmp_path):
    classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-d',str(classes),str(FIXTURE/'RepairFixture.java')],check=True)
    signature='fixture.RepairFixture.calculate(int)'
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(FIXTURE)],[signature],[Evidence('doc','javadoc','Return twice x, with one extra unit when x is positive.'),Evidence('test','test_assertion','calculate(2) == 5')],[TestExpectation('test',signature,{'x':2},5,evidence_id='test')],classpath=[str(classes)],entrypoints=['fixture.RepairFixture.main([Ljava/lang/String;)V'])
    raw={'required_requirements':['r1'],'behaviors':[{'id':'positive','method':signature,'kind':'normal_behavior','clauses':[{'id':'pre','kind':'requires','expression':'x > 0','evidence_ids':['doc'],'requirement_id':'r1'},{'id':'post','kind':'ensures','expression':r'\result == x * 2 + 1','evidence_ids':['doc','test'],'requirement_id':'r1'}]}]}
    return bundle,raw,tmp_path


def reviewer(spec,*args):
    return {'checks':[{'clause_id':c.id,'status':'PASS','reason':'Controlled fixture expected behavior'} for b in spec.behaviors for c in b.clauses]}


@pytest.mark.parametrize('expr,bindings,old,expected',[
    (r'\result == x + 1',{'x':2,r'\result':3},None,True),
    (r'\result > \old(x)',{r'\result':5},{'x':4},True),
    ('x != null && x.length > 0',{'x':None},None,False),
    ('x > 0 ==> x >= 1',{'x':-1},None,True),
    ('-5 % 2 == -1',{},None,True),
])
def test_supported_expression_semantics(expr,bindings,old,expected):
    assert evaluate(parse(expr),bindings,old)==expected


def test_calls_not_executed():
    with pytest.raises(UnknownValue):evaluate(parse('x.get() == 0'),{'x':{}})


def test_overloads_have_exact_identity():
    methods=SourceIndex([str(FIXTURE)]).methods
    assert methods['fixture.RepairFixture.calculate(int)'].bytecode_signature=='fixture.RepairFixture.calculate(I)I'
    assert methods['fixture.RepairFixture.calculate(java.lang.String)'].bytecode_signature=='fixture.RepairFixture.calculate(Ljava/lang/String;)I'


@pytest.mark.integration
def test_correct_expected_contract_not_rejected_for_buggy_code(setup):
    bundle,raw,tmp=setup
    report=validate(FormalSpecBundle.from_dict(raw),bundle,DependencySlice({},status='PASS'),tmp/'validation',reviewer,skip_runtime=True)
    assert report.accepted,[(x.check,x.status,x.reason) for x in report.checks if x.status in (Status.FAIL,Status.UNKNOWN)]


@pytest.mark.integration
@pytest.mark.parametrize('mutation,check',[
    ('wrong_result','test_expectation'),('exclude_input','test_input_coverage'),('invented_symbol','symbols'),('tautology','concreteness'),('syntax','subset_syntax')
])
def test_bad_contracts_rejected(setup,mutation,check):
    bundle,raw,tmp=setup
    clauses=raw['behaviors'][0]['clauses']
    if mutation=='wrong_result':clauses[1]['expression']=r'\result == 4'
    if mutation=='exclude_input':clauses[0]['expression']='x > 100'
    if mutation=='invented_symbol':clauses[1]['expression']=r'\result == invented'
    if mutation=='tautology':clauses[1]['expression']='true'
    if mutation=='syntax':clauses[1]['expression']=r'\result === x'
    report=validate(FormalSpecBundle.from_dict(raw),bundle,DependencySlice({},status='PASS'),tmp/'validation',reviewer)
    assert not report.accepted
    assert any(c.check==check and c.status==Status.FAIL for c in report.checks)


@pytest.mark.integration
def test_no_reviewer_remains_unknown(setup):
    bundle,raw,tmp=setup
    report=validate(FormalSpecBundle.from_dict(raw),bundle,DependencySlice({},status='PASS'),tmp/'validation')
    assert not report.accepted
    assert any(c.check=='evidence_review' and c.status==Status.UNKNOWN for c in report.checks)


@pytest.mark.integration
def test_completed_graph_does_not_hide_unresolved_selected_call(setup):
    bundle,raw,tmp=setup
    dependency=DependencySlice({},status='PASS',configuration={'test0':{'unresolved_in_slice':['fixture.library()I']}})
    report=validate(FormalSpecBundle.from_dict(raw),bundle,dependency,tmp/'validation',reviewer)
    assert not report.accepted
    assert any(c.check=='dependency_semantics' and c.status==Status.UNKNOWN for c in report.checks)


@pytest.mark.integration
def test_private_contract_checks_declarations_without_unrelated_library_body_errors(tmp_path):
    source=tmp_path/'Visibility.java'
    source.write_text('''import java.util.Iterator;
public class Visibility implements Iterator<String> {
 private int value;
 private int target() { return value; }
 public boolean hasNext() { value++; return value < 5; }
 public String next() { return "x"; }
}''')
    method='Visibility.target()'
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],[method],[])
    index=SourceIndex(bundle.source_roots)
    def check(expression,directory):
        spec=FormalSpecBundle.from_dict({'required_requirements':['r'], 'behaviors':[{'id':'b','method':method,'kind':'normal_behavior','clauses':[{'id':'c','kind':'ensures','expression':expression,'evidence_ids':['doc'],'requirement_id':'r'}]}]})
        return openjml_check(spec,bundle,index,tmp_path/directory)
    status,reason=check(r'\result == this.value','valid')
    assert status==Status.PASS,reason
    context=json.loads((tmp_path/'valid/openjml-context.json').read_text())
    assert context['sources'][0]['erased_method_bodies']==3 and source.read_text().count('value++')==1
    status,reason=check(r'\result == nonexistent','invalid')
    assert status==Status.FAIL and 'nonexistent' in reason


class RecordedClient:
    def __init__(self,responses):self.responses=iter(responses)
    def complete(self,system,prompt):return Response(json.dumps(next(self.responses)),12,8,'recorded-test-fixture')


@pytest.mark.integration
def test_feedback_retry_and_isolated_artifacts(setup):
    bundle,raw,tmp=setup
    wrong=json.loads(json.dumps(raw));wrong['behaviors'][0]['clauses'][1]['expression']=r'\result == 4'
    judge={'checks':[{'clause_id':'pre','status':'PASS'},{'clause_id':'post','status':'PASS'}]}
    result=Pipeline(RecordedClient([wrong,raw]),RecordedClient([judge,judge]),tmp/'runs',2,skip_runtime=True).run(bundle,DependencySlice({},status='PASS'))
    assert result['success'] and result['attempts_used']==2
    assert result['input_tokens']==48
    assert Path(result['artifact_dir'],'1-validation.json').is_file()
    retry=json.loads(Path(result['artifact_dir'],'2-generation-request.json').read_text())
    assert 'Contradicts expected result' in retry['prompt']


@pytest.mark.integration
def test_public_contract_may_name_private_state_via_spec_public(tmp_path):
    """Regression: Codec-8 `ensures pos == outPos` on a public method (OpenJML visibility)."""
    source=tmp_path/'Buffer.java'
    source.write_text('''public class Buffer {
 private int pos;
 int limit;
 protected int mark;
 private static int scale(int x) { return 2 * x; }
 public int advance(int n) { pos += n; return pos; }
}''')
    method='Buffer.advance(int)'
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],[method],[])
    index=SourceIndex(bundle.source_roots)
    def check(expression,directory):
        spec=FormalSpecBundle.from_dict({'required_requirements':['r'],'behaviors':[{'id':'b','method':method,'kind':'normal_behavior','clauses':[{'id':'c','kind':'ensures','expression':expression,'evidence_ids':['doc'],'requirement_id':'r'}]}]})
        return openjml_check(spec,bundle,index,tmp_path/directory)
    status,reason=check(r'\result == pos && pos == \old(pos) + n && limit >= mark - scale(0)','visible')
    assert status==Status.PASS,reason
    assert 'spec_public' not in source.read_text()
    status,reason=check(r'\result == missing','invalid')
    assert status==Status.FAIL and 'missing' in reason


@pytest.mark.integration
def test_symbols_accept_type_scopes_generic_targets_and_jml_pure_library_calls(tmp_path):
    """Regression: `Double.isNaN(x)` misread as a variable, generic targets
    unresolved (Collections-26) and JDK calls lacking purity (String/Map)."""
    package=tmp_path/'demo';package.mkdir()
    (package/'Kind.java').write_text('package demo; public enum Kind { A, B }')
    (package/'Lib.java').write_text('''package demo;
import java.util.*;
public class Lib {
  int counter;
  public static <E> Iterator<E> first(Comparator<? super E> c, Collection<Iterator<? extends E>> its) { return null; }
  public double ratio(double x, String s, Map<String,Integer> m, Kind k) { return x; }
  public int bump() { counter++; return counter; }
}''')
    signature='demo.Lib.ratio(double, java.lang.String, java.util.Map, demo.Kind)'
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],[signature],[Evidence('doc','javadoc','fixture')])
    def checks(method,expression):
        spec=FormalSpecBundle.from_dict({'required_requirements':['r'],'behaviors':[{'id':'b','method':method,'kind':'normal_behavior','clauses':[{'id':'c','kind':'ensures','expression':expression,'evidence_ids':['doc'],'requirement_id':'r'}]}]})
        report=validate(spec,bundle,DependencySlice({},status='PASS'),tmp_path/('v'+str(len(list(tmp_path.iterdir())))),reviewer)
        return {(c.check):(c.status,c.reason) for c in report.checks if c.check in ('symbols','purity')}
    result=checks(signature,r'Double.isNaN(x) || (s.length() > 0 && s.substring(0, 1).equals("a") && m.containsKey(s) && m.get(s) != null && k == demo.Kind.A)')
    assert result['symbols'][0]==Status.PASS and result['purity'][0]==Status.PASS,result
    generic='demo.Lib.first(java.util.Comparator, java.util.Collection)'
    result=checks(generic,r'\result == null || its.isEmpty() == false')
    assert result['symbols'][0]==Status.PASS,result
    result=checks(signature,r'\result == x && bump() > 0')
    assert result['purity'][0]==Status.FAIL and 'Writes observable state' in result['purity'][1],result


@pytest.mark.integration
def test_closed_world_dispatch_only_for_methods_without_project_overrides(tmp_path):
    package=tmp_path/'demo';package.mkdir()
    (package/'Shape.java').write_text('''package demo;
public class Shape {
  int sides;
  public int sides() { return sides; }
  public int area() { return 0; }
  public int target(Shape s) { return s.sides(); }
}''')
    (package/'Square.java').write_text('package demo; public class Square extends Shape { int calls; public int area() { calls++; return 4; } public int perimeter() { return 4 * sides; } }')
    (package/'Use.java').write_text('package demo; class Use { Object o = new Shape() { public int sides() { return 9; } }; }')
    index=SourceIndex([str(tmp_path)])
    closed=index.unoverridden()
    assert 'demo.Shape.target(demo.Shape)' in closed
    assert 'demo.Shape.area()' not in closed and 'demo.Shape.sides()' not in closed
    (package/'Use.java').unlink()
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],['demo.Shape.target(demo.Shape)'],[Evidence('doc','javadoc','fixture')])
    def purity(expression):
        spec=FormalSpecBundle.from_dict({'required_requirements':['r'],'behaviors':[{'id':'b','method':'demo.Shape.target(demo.Shape)','kind':'normal_behavior','clauses':[{'id':'c','kind':'ensures','expression':expression,'evidence_ids':['doc'],'requirement_id':'r'}]}]})
        report=validate(spec,bundle,DependencySlice({},status='PASS'),tmp_path/('v'+str(len(list(tmp_path.iterdir())))),reviewer)
        return next(c for c in report.checks if c.check=='purity')
    assert purity(r'\result == s.sides()').status==Status.PASS
    # Overridden in the project: every override is checked; Square.area writes.
    overridden=purity(r'\result == s.area()')
    assert overridden.status==Status.FAIL and 'Writes observable state' in overridden.reason


class ToolClient:
    """Scripted tool-calling client: emits a fixed sequence of tool calls."""
    def __init__(self,steps):self.steps=iter(steps);self.seen=[]
    def chat(self,messages,tools):
        self.seen.append(messages[-1])
        name,arguments=next(self.steps)
        return Response('',30,10,'recorded-test-fixture',[{'id':'call'+str(len(self.seen)),'type':'function','function':{'name':name,'arguments':json.dumps(arguments)}}])


@pytest.mark.integration
def test_agent_writer_uses_tools_and_submits_only_checked_contracts(setup):
    bundle,raw,tmp=setup
    wrong=json.loads(json.dumps(raw));wrong['behaviors'][0]['clauses'][1]['expression']=r'\result == 4'
    writer=ToolClient([('read_method',{'method':'fixture.RepairFixture.calculate(int)'}),('check_contract',{'contract':wrong}),
                       ('submit_contract',{'contract':wrong}),('submit_contract',{'contract':raw})])
    judge={'checks':[{'clause_id':'pre','status':'PASS'},{'clause_id':'post','status':'PASS'}]}
    result=Pipeline(writer,RecordedClient([judge]),tmp/'runs',1,agent_steps=6,skip_runtime=True).run(bundle,DependencySlice({},status='PASS'))
    assert result['success'],result
    tools=[m for m in writer.seen if m.get('role')=='tool']
    assert 'return value - 1' in tools[0]['content'] or 'value - 1' in tools[0]['content']
    assert 'Contradicts expected result' in tools[1]['content']
    assert tools[2]['content'].startswith('Not submitted')
    transcript=json.loads(Path(result['artifact_dir'],'1-agent-transcript.json').read_text())
    assert [t['tool'] for t in transcript['transcript']]==['read_method','check_contract','submit_contract','submit_contract']
    assert result['input_tokens']==4*30+12


@pytest.mark.integration
def test_openjml_errors_outside_contract_are_tool_limitations(tmp_path):
    """Regression: JacksonDatabind-77 project code OpenJML cannot type-check."""
    source=tmp_path/'Box.java'
    source.write_text('''public class Box {
 private int size;
 public int size() { return size; }
 static <T> T make(Class<T> c) { return null; }
 static Object broken(Class<?> c) { return (Object) make(c).toString(); }
}''')
    method='Box.size()'
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],[method],[])
    index=SourceIndex(bundle.source_roots)
    def check(expression,directory):
        spec=FormalSpecBundle.from_dict({'required_requirements':['r'],'behaviors':[{'id':'b','method':method,'kind':'normal_behavior','clauses':[{'id':'c','kind':'ensures','expression':expression,'evidence_ids':['doc'],'requirement_id':'r'}]}]})
        return openjml_check(spec,bundle,index,tmp_path/directory)
    status,reason=check(r'\result == size','valid')
    assert status==Status.PASS,reason
    status,reason=check(r'\result == missing','invalid')
    assert status==Status.FAIL and 'missing' in reason


@pytest.mark.integration
def test_existing_at_comments_in_project_source_are_not_jml(tmp_path):
    """Regression: Lang-30 `//@Immutable` comment parsed as a JML token."""
    source=tmp_path/'Tag.java'
    source.write_text('''//@Immutable
public class Tag {
 /*@ not a contract @*/
 private int size;
 public int size() { return size; }
}''')
    method='Tag.size()'
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],[method],[])
    spec=FormalSpecBundle.from_dict({'required_requirements':['r'],'behaviors':[{'id':'b','method':method,'kind':'normal_behavior','clauses':[{'id':'c','kind':'ensures','expression':r'\result == size','evidence_ids':['doc'],'requirement_id':'r'}]}]})
    status,reason=openjml_check(spec,bundle,SourceIndex(bundle.source_roots),tmp_path/'check')
    assert status==Status.PASS,reason
    assert source.read_text().startswith('//@Immutable')


def test_read_sources_become_citable_evidence(setup):
    from formal_spec.agent import Toolbox
    bundle,raw,tmp=setup
    box=Toolbox(bundle,DependencySlice({},status='PASS'),None,tmp/'agent')
    text=box.read_method('fixture.RepairFixture.twice(int)')
    assert text.startswith('// evidence id: read-source:fixture.RepairFixture.twice(int)')
    assert any(e.id=='read-source:fixture.RepairFixture.twice(int)' and 'x * 2' in e.text for e in bundle.evidence)
    box.read_method('fixture.RepairFixture.twice(int)')
    assert sum(e.id.startswith('read-source:') for e in bundle.evidence)==1


def test_agent_problems_follow_final_acceptance_rule():
    """Regression: Chart-2 writer resubmitted 30 times against a tolerated limitation."""
    from formal_spec.agent import Toolbox
    def report(*checks):return ValidationReport([Check(*c) for c in checks])
    tool=('c1','jml_syntax_types',Status.UNKNOWN,'OPENJML_TOOL_LIMITATION: crash outside the contract')
    ok=[('c1','symbols',Status.PASS),('c1','purity',Status.PASS),('bundle','runtime_bug_detection',Status.PASS,'detects')]
    problems,notes=Toolbox._problems(report(tool,*ok),True)
    assert problems==[] and any('tolerated' in n for n in notes)
    problems,_=Toolbox._problems(report(tool,('c1','symbols',Status.FAIL,'x'),*ok[1:]),True)
    assert any('symbols' in p for p in problems)
    problems,_=Toolbox._problems(report(('c1','purity',Status.UNKNOWN,'No pure summary'),*ok[:1],ok[2]),True)
    assert any('purity' in p for p in problems)
    problems,notes=Toolbox._problems(report(('bundle','dependency_semantics',Status.UNKNOWN,'unresolved'),*ok),True)
    assert problems==[]
