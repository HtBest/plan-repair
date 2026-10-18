from pathlib import Path
import pytest

from formal_spec.models import *
from formal_spec.source import SourceIndex,extract_expectations
from formal_spec.tools import java_analysis
from formal_spec.validation.checker import validate
from formal_spec.validation.expressions import parse,evaluate,UnknownValue

FIXTURE=Path(__file__).parent/'fixtures/java'


@pytest.mark.integration
def test_transitive_purity_and_unknowns(tmp_path):
    calls={'pure':'transitive(2)','mutation':'hiddenMutation()','recursion':'recursive(2)','library':'unknownLibrary(2)',
           'array_clone':'arraySnapshot() != null','object_clone':'objectClone() != null'}
    response=java_analysis({'operation':'symbols','file':str(FIXTURE/'PurityFixture.java'),
        'method':'fixture.PurityFixture.leaf(int)','source_roots':[str(FIXTURE)],'classpath':[],
        'clauses':[{'id':name,'java_expression':call if name.endswith('_clone') else call+' >= 0'} for name,call in calls.items()]},tmp_path)
    statuses={r['id']:r['purity'] for r in response['checks']}
    # A write-free recursive cycle writes nothing (greatest fixed point); its
    # termination is exercised by the runtime contract check, not assumed here.
    assert statuses=={'pure':'PASS','mutation':'FAIL','recursion':'PASS','library':'UNKNOWN',
                     'array_clone':'PASS','object_clone':'FAIL'}


@pytest.mark.integration
def test_cross_file_array_snapshot_and_mutating_clone(tmp_path):
    root=tmp_path/'source';package=root/'purity';package.mkdir(parents=True)
    (package/'Snapshot.java').write_text('''package purity;
public final class Snapshot {
 private int[] values = {1, 2};
 private int changes;
 public int[] getValues() { return values != null ? values.clone() : null; }
 private static final class Trap {
  private int changes;
  @Override public Trap clone() { changes++; return this; }
 }
 private Trap trap = new Trap();
 public Object changed() { return trap.clone(); }
}''')
    target=package/'Target.java'
    target.write_text('''package purity;
public final class Target {
 private Snapshot snapshot;
 public int entry() { return 1; }
}''')
    response=java_analysis({'operation':'symbols','file':str(target),
        'method':'purity.Target.entry()','source_roots':[str(root)],'classpath':[],
        'clauses':[{'id':'array','java_expression':'snapshot.getValues() == null'},
                   {'id':'object','java_expression':'snapshot.changed() == null'}]},tmp_path/'analysis')
    assert {r['id']:(r['symbols'],r['purity']) for r in response['checks']}=={
        'array':('PASS','PASS'),'object':('PASS','FAIL')}


def test_junit_messages_and_exceptions(tmp_path):
    source=tmp_path/'Tests.java'
    source.write_text('''package fixture;
class Tests {
 void testMessage() { assertEquals("reason", 3, PurityFixture.leaf(2)); }
 void testThrows() { assertThrows(IllegalArgumentException.class, () -> PurityFixture.requirePositive(-1)); }
 @Test(expected=IllegalArgumentException.class)
 void testAnnotation() { PurityFixture.requirePositive(-2); }
 void testUnknown() { assertEquals(2, object.get()); }
}''')
    index=SourceIndex([str(FIXTURE),str(tmp_path)])
    tests=[m for m in index.methods.values() if m.owner=='fixture.Tests']
    expectations,_=extract_expectations(index,tests,set(index.methods))
    resolved=[e for e in expectations if e.status=='RESOLVED']
    assert len(resolved)==3
    assert resolved[0].inputs=={'x':2} and resolved[0].expected==3
    assert all(e.expected_exception=='java.lang.IllegalArgumentException' for e in resolved[1:])
    assert any(e.status=='UNKNOWN' for e in expectations)


@pytest.mark.integration
def test_state_and_exception_contracts(tmp_path):
    def reviewer(s,*_):return {'checks':[{'clause_id':c.id,'status':'PASS'} for b in s.behaviors for c in b.clauses]}
    for method,kind,expr,test in [
        ('fixture.PurityFixture.bump(int)','normal_behavior',r'count == \old(count) + x',TestExpectation('t','fixture.PurityFixture.bump(int)',{'x':2},5,old_state={'count':3},state={'count':5})),
        ('fixture.PurityFixture.requirePositive(int)','exceptional_behavior','true',TestExpectation('t','fixture.PurityFixture.requirePositive(int)',{'x':-1},expected_exception='java.lang.IllegalArgumentException'))]:
        clause=Clause('c','ensures' if kind=='normal_behavior' else 'signals',expr,['doc'],'r',None if kind=='normal_behavior' else 'java.lang.IllegalArgumentException')
        spec=FormalSpecBundle([Behavior('b',method,kind,[clause])],['r'])
        bundle=EvidenceBundle('fixture',str(tmp_path),[str(FIXTURE)],[method],[Evidence('doc','javadoc','Controlled expected behavior')],[test])
        report=validate(spec,bundle,DependencySlice({},status='PASS'),tmp_path/kind,reviewer,skip_runtime=True)
        assert report.accepted,[(c.check,c.status,c.reason) for c in report.checks if c.status in (Status.UNKNOWN,Status.FAIL)]


def test_exact_integer_division_and_java_array_bounds():
    assert evaluate(parse('9007199254740993 / 3'),{})==3002399751580331
    assert evaluate(parse('-5 % 2'),{})==-1
    with pytest.raises(UnknownValue):evaluate(parse('a[-1]'),{'a':[1,2]})
    with pytest.raises(UnknownValue):evaluate(parse(r'\result == "same"'),{r'\result':'same'})


def test_expectation_mapping_does_not_guess_mutated_values_or_java_overflow(tmp_path):
    source=tmp_path/'Mapping.java'
    source.write_text('''class Mapping {
 public static int target(int x) { return x + 1; }
 public int instance(int x) { return x + 1; }
 void good() { int x = 2; assertEquals(3, target(x)); }
 void mutated() { int x = 1; if (flag()) x = 2; assertEquals(3, target(x)); }
 void overflow() { assertEquals(0, target((2147483647 + 1) / 2)); }
 @Test(expected=IllegalArgumentException.class)
 void receiver() { instance(-1); }
}''')
    index=SourceIndex([str(tmp_path)])
    tests=[m for m in index.methods.values() if m.name in ('good','mutated','overflow','receiver')]
    expectations,_=extract_expectations(index,tests,set(index.methods))
    by_test={e.id.split('(')[0].rsplit('.',1)[-1]:e for e in expectations}
    assert by_test['good'].status=='RESOLVED' and by_test['good'].inputs=={'x':2}
    assert all(by_test[name].status=='UNKNOWN' for name in ('mutated','overflow','receiver'))


def test_fresh_scalar_receiver_prestate_without_guessing_poststate(tmp_path):
    source=tmp_path/'State.java'
    source.write_text('''class State {
 int count;
 State(int initial) { this.count = initial; }
 int bump(int amount) { count += amount; return count; }
}
class StateTest {
 void fresh() { State s = new State(3); assertEquals(5, s.bump(2)); }
 void alias() { State s = new State(3); State alias = s; assertEquals(5, s.bump(2)); }
 void used() { State s = new State(3); s.bump(1); assertEquals(5, s.bump(2)); }
}''')
    index=SourceIndex([str(tmp_path)])
    expectations,_=extract_expectations(index,[m for m in index.methods.values() if m.owner=='StateTest'],set(index.methods))
    by_test={e.id.split('(')[0].rsplit('.',1)[-1]:e for e in expectations}
    assert by_test['fresh'].status=='RESOLVED'
    assert by_test['fresh'].inputs=={'amount':2} and by_test['fresh'].expected==5
    assert by_test['fresh'].old_state=={'count':3,'this':{'count':3}}
    assert by_test['fresh'].state=={}  # The buggy execution is not the intended post-state.
    assert by_test['alias'].status==by_test['used'].status=='UNKNOWN'


@pytest.mark.integration
def test_allocation_purity_uses_constructor_bodies_and_jml_specs(tmp_path):
    root=tmp_path/'src';package=root/'alloc';package.mkdir(parents=True)
    (package/'Point.java').write_text('''package alloc;
public final class Point {
  private final int x; private int[] cache = new int[2];
  static int created;
  public Point(int x) { this.x = x; }
  public Point(int x, boolean count) { this.x = x; created++; }
  public int x() { return x; }
}''')
    target=package/'Use.java'
    target.write_text('''package alloc;
public final class Use {
  public static int fresh(int v) { return new Point(v).x(); }
  public static int counted(int v) { return new Point(v, true).x(); }
  public static String text(int v) { return new StringBuilder("a").toString(); }
  public static int entry(int v) { return v; }
}''')
    response=java_analysis({'operation':'symbols','file':str(target),'method':'alloc.Use.entry(int)','source_roots':[str(root)],'classpath':[],
        'pure_allowlist':[m for m in __import__('formal_spec.validation.checker',fromlist=['x']).JML_PURE_METHODS if m],
        'clauses':[{'id':'fresh','java_expression':'fresh(1) == 1'},{'id':'counted','java_expression':'counted(1) == 1'},{'id':'library','java_expression':'text(1) != null'}]},tmp_path/'analysis')
    assert {r['id']:r['purity'] for r in response['checks']}=={'fresh':'PASS','counted':'FAIL','library':'PASS'}


@pytest.mark.integration
def test_interface_calls_are_pure_when_every_project_implementation_is(tmp_path):
    """Regression: Chart-2 XYDataset.getXValue had 'No body' (interface method)."""
    root=tmp_path/'src';package=root/'iface';package.mkdir(parents=True)
    (package/'Data.java').write_text('package iface; public interface Data { int count(); int value(int i); }')
    (package/'Fixed.java').write_text('package iface; public class Fixed implements Data { private final int[] v = {1}; public int count() { return v.length; } public int value(int i) { return v[i]; } }')
    (package/'Lazy.java').write_text('package iface; public class Lazy implements Data { private int calls; public int count() { calls++; return 1; } public int value(int i) { return i; } }')
    (package/'Base.java').write_text('package iface; public class Base { protected final int n; public Base(int n) { this.n = n; } }')
    (package/'Child.java').write_text('package iface; public class Child extends Base { public Child() { super(3); } public int n() { return n; } }')
    target=package/'Use.java'
    target.write_text('package iface; public final class Use { public static int entry(Data d) { return 0; } }')
    response=java_analysis({'operation':'symbols','file':str(target),'method':'iface.Use.entry(iface.Data)','source_roots':[str(root)],'classpath':[],
        'overrides':SourceIndex([str(root)]).overrides(),'unoverridden':sorted(SourceIndex([str(root)]).unoverridden()),
        'clauses':[{'id':'value','java_expression':'d.value(0) >= 0'},{'id':'count','java_expression':'d.count() > 0'},{'id':'child','java_expression':'new Child().n() == 3'}]},tmp_path/'analysis')
    assert {r['id']:r['purity'] for r in response['checks']}=={'value':'PASS','count':'FAIL','child':'PASS'},response
