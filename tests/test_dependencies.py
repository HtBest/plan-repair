from pathlib import Path
import subprocess

import pytest

from formal_spec.models import EvidenceBundle, DependencySlice
from formal_spec.dependency import extract_slice, prune_coverage
from formal_spec.dependency.coverage import collect_coverage
from formal_spec.source import SourceIndex,build_evidence
from formal_spec.dependency.slicing import select_criterion
from formal_spec.tools import java_analysis,tool_path
import os

ROOT=Path(__file__).resolve().parents[1]


@pytest.mark.integration
@pytest.mark.parametrize('body,summarized', [('return value;',True),('value++; return value;',False)])
def test_bytecode_getter_summary_keeps_writers_and_rejects_mutation(tmp_path,body,summarized):
    source=tmp_path/'GetterFixture.java'
    source.write_text('''public class GetterFixture {
 static final class Box { int value; int get() { BODY } }
 static void writer(Box b) { b.value = 7; }
 static int calculate() { Box b = null; return b.get(); }
 public static void main(String[] args) { calculate(); }
}'''.replace('BODY',body))
    classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-d',str(classes),str(source)],check=True)
    result=java_analysis({'operation':'slice','classpath':str(classes),
        'entrypoints':['GetterFixture.main([Ljava/lang/String;)V'],
        'coverage_entrypoints':['GetterFixture.writer(LGetterFixture$Box;)V'],
        'criterion':{'method':'GetterFixture.calculate()I','line':4},
        'exclusions':str(tool_path('wala_exclusions'))},tmp_path/'analysis',90)
    config=result['configuration']
    assert bool(config['bytecode_summaries_in_slice'])==summarized
    if summarized:
        assert not config['unresolved_in_slice']
        assert any('BYTECODE_GETTER_HEAP_DEP' in e['kinds'] for e in result['edges'])
        assert any(n['method'].startswith('GetterFixture.writer(') for n in result['nodes'])
        assert 'null receiver throws NPE' in config['bytecode_summaries_in_slice'][0]
    else:assert any('Box.get()' in call for call in config['unresolved_in_slice'])


@pytest.mark.integration
def test_real_sdg_slice_and_failing_test_coverage(tmp_path):
    source=ROOT/'tests/fixtures/java';classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-d',str(classes),str(source/'RepairFixture.java')],check=True)
    # A corrupt ZIP test resource must not prevent class coverage reporting.
    (classes/'malformed-test-resource.zip').write_bytes(b'PK\x03\x04broken')
    covered,record=collect_coverage(['java','-cp',str(classes),'fixture.RepairFixture'],tmp_path,[str(classes)],tmp_path/'coverage')
    assert record['status']=='PASS' and record['returncode']==1
    assert 'fixture.RepairFixture.twice(I)I' in covered
    assert not any('unused' in m for m in covered)
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(source)],['fixture.RepairFixture.calculate(int)'],[],classpath=[str(classes)],entrypoints=['fixture.RepairFixture.main([Ljava/lang/String;)V'],metadata={'criterion':{'method':'fixture.RepairFixture.calculate(I)I','line':8}})
    result=extract_slice(bundle,covered,tmp_path/'analysis')
    assert result.status=='PASS',result.unknowns
    assert {'fixture.RepairFixture.calculate(I)I','fixture.RepairFixture.twice(I)I'} <= {n['method'] for n in result.nodes}
    assert result.edges
    assert any('CONTROL' in str(e['kinds']).upper() for e in result.edges)
    assert not any('unused' in n['method'] or 'Ljava/lang/String;)I' in n['method'] for n in result.nodes)


def test_missing_coverage_is_not_accepted():
    empty=DependencySlice({},nodes=[{'id':'a','method':'m'},{'id':'b','method':'n'}],edges=[{'from':'a','to':'b'}],status='PASS')
    result=prune_coverage(empty,['m'])
    assert len(result.nodes)==1 and result.edges==[]
    result=prune_coverage(result,[])
    assert result.status=='UNKNOWN'


def test_failure_criterion_handles_helpers_fail_and_innermost_cause(tmp_path):
    source=tmp_path/'Same.java'
    source.write_text('''class Same {
  void helper(int actual) { org.junit.Assert.assertEquals(3, actual); }
  void missingException() { org.junit.Assert.fail("expected exception"); }
  void same(Object a, Object b) { org.junit.Assert.assertSame(a, b); }
  int origin(int x) { return 9 / x; }
  int wrapper(int x) { return origin(x); }
}
''')
    index=SourceIndex([str(tmp_path)])
    bundle=EvidenceBundle('fixture',str(tmp_path),[str(tmp_path)],[],[],stacktrace='junit.framework.AssertionFailedError\n at Same.helper(Same.java:2)')
    criterion=select_criterion(bundle,index)
    assert criterion['assertion']=='assertEquals' and criterion['method']=='Same.helper(I)V'
    bundle.stacktrace='java.lang.AssertionError\n at Same.missingException(Same.java:3)'
    assert select_criterion(bundle,index)['failure_call']=='fail'
    bundle.stacktrace='java.lang.AssertionError: expected same\n at Same.same(Same.java:4)'
    assert select_criterion(bundle,index)['assertion']=='assertSame'
    bundle.stacktrace='java.lang.RuntimeException\n at Same.wrapper(Same.java:6)\nCaused by: java.lang.ArithmeticException\n at Same.origin(Same.java:5)'
    assert select_criterion(bundle,index)['method']=='Same.origin(I)I'
    # A stack frame must not bind a different class with the same file/line.
    bundle.stacktrace='java.lang.RuntimeException\n at Other.origin(Same.java:5)'
    with pytest.raises(ValueError,match='No reliable'):select_criterion(bundle,index)


@pytest.mark.integration
def test_type_field_heap_records_conservative_dependency_mode(tmp_path):
    # The scalar SDG is combined with explicit conservative heap def/use edges.
    # This test checks the declared mode, rather than calling it WALA FULL.
    source=ROOT/'tests/fixtures/java';classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-d',str(classes),str(source/'RepairFixture.java')],check=True)
    request={'operation':'slice','classpath':str(classes),'entrypoints':['fixture.RepairFixture.main([Ljava/lang/String;)V'],
             'criterion':{'method':'fixture.RepairFixture.calculate(I)I','line':8},'exclusions':str(tool_path('wala_exclusions')),
             'heap_model':'type-field','slice_algorithm':'graph-reachability'}
    result=java_analysis(request,tmp_path/'analysis',90)
    assert result['status']=='PASS' and 'heap def/use' in result['configuration']['data_dependence']
    assert result['configuration']['heap_model']=='type-field'
    assert {'fixture.RepairFixture.calculate(I)I','fixture.RepairFixture.twice(I)I'} <= {n['method'] for n in result['nodes']}
    assert result['edges']


@pytest.mark.integration
@pytest.mark.parametrize('returns', ['int', 'void'])
def test_expected_exception_failure_tracks_callee_completion(tmp_path, returns):
    junit=tmp_path/'org/junit';junit.mkdir(parents=True)
    (junit/'Assert.java').write_text('package org.junit; public class Assert { public static void fail(String message) { throw new AssertionError(message); } }')
    source=tmp_path/'MissingException.java'
    source.write_text('''public class MissingException {
 static TYPE target(int value) { if(value < 0) throw new IllegalArgumentException(); RETURN }
 static void test() { target(1); org.junit.Assert.fail("expected exception"); }
 public static void main(String[] args) { test(); }
 static int unused() { return 100; }
}'''.replace('TYPE',returns).replace('RETURN','return value;' if returns=='int' else 'return;'))
    classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-d',str(classes),str(source),str(junit/'Assert.java')],check=True)
    result=java_analysis({'operation':'slice','classpath':str(classes),
        'entrypoints':['MissingException.main([Ljava/lang/String;)V'],
        'criterion':{'method':'MissingException.test()V','line':3,'failure_call':'fail'},
        'exclusions':str(tool_path('wala_exclusions'))},tmp_path/'analysis',90)
    assert result['status']=='PASS'
    assert any(n['method'].startswith('MissingException.target(') and n['line']==2 for n in result['nodes'])
    assert any('CALL_COMPLETION_DEP' in e['kinds'] for e in result['edges'])
    assert result['configuration']['call_completion_edges']>0
    assert not any('unused' in n['method'] for n in result['nodes'])


@pytest.mark.integration
def test_heap_def_use_preserves_cross_object_writes_and_arrays(tmp_path):
    source=tmp_path/'HeapFixture.java'
    source.write_text('''public class HeapFixture {
  static class Box { int value; }
  static void first(Box a) { a.value = 7; }
  static void other(Box b) { b.value = 8; }
  static void arrayFirst(int[] a) { a[0] = 9; }
  static void arrayOther(int[] b) { b[0] = 10; }
  static int calculate() {
    Box a = new Box(); Box b = new Box();
    int[] x = new int[1]; int[] y = new int[1];
    first(a); other(b); arrayFirst(x); arrayOther(y);
    return a.value + x[0] + x.length;
  }
}
''')
    classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-d',str(classes),str(source)],check=True)
    request={'operation':'slice','classpath':str(classes),'entrypoints':['HeapFixture.calculate()I'],
             'criterion':{'method':'HeapFixture.calculate()I','line':11},'exclusions':str(tool_path('wala_exclusions')),
             'heap_flow':'flow-insensitive','slice_algorithm':'graph-reachability'}
    slices={heap:java_analysis({**request,'heap_model':heap},tmp_path/heap,90) for heap in ('allocation-site','type-field')}
    for result in slices.values():
        assert result['status']=='PASS'
        assert any('HEAP_DATA_DEP' in e['kinds'] for e in result['edges'])
        assert {'HeapFixture.first(LHeapFixture$Box;)V','HeapFixture.arrayFirst([I)V'} <= {n['method'] for n in result['nodes']}
        assert any('arraylength' in n['code'] for n in result['nodes'])
    def ordinary(d):return {(n['method'],n['code']) for n in d['nodes'] if n['kind']=='NORMAL'}
    assert ordinary(slices['allocation-site']) <= ordinary(slices['type-field'])


@pytest.mark.integration
def test_covered_reflection_dispatch_has_real_parameter_return_dependencies(tmp_path):
    source=tmp_path/'ReflectionFixture.java'
    source.write_text('''public class ReflectionFixture {
  interface Engine { int compute(int x); }
  public static class Real implements Engine {
    public int compute(int x) { return twice(x); }
  }
  static int twice(int x) { return x * 2; }
  public static int run(String name) throws Exception {
    Engine engine = (Engine) Class.forName(name).newInstance();
    return engine.compute(2);
  }
}
''')
    classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-d',str(classes),str(source)],check=True)
    result=java_analysis({'operation':'slice','classpath':str(classes),
        'entrypoints':['ReflectionFixture.run(Ljava/lang/String;)I'],
        'coverage_entrypoints':['ReflectionFixture$Real.compute(I)I','ReflectionFixture$Real.<init>()V','ReflectionFixture.twice(I)I'],
        'criterion':{'method':'ReflectionFixture.run(Ljava/lang/String;)I','line':9},
        'exclusions':str(tool_path('wala_exclusions'))},tmp_path/'analysis',90)
    assert result['status']=='PASS'
    assert result['configuration']['dispatch_fallback']>0
    assert any('CONSERVATIVE_DISPATCH_DEP' in edge['kinds'] for edge in result['edges'])
    assert {'ReflectionFixture$Real.compute(I)I','ReflectionFixture.twice(I)I'} <= {n['method'] for n in result['nodes']}


@pytest.mark.integration
def test_inherited_junit_overload_binds_actual_argument(tmp_path):
    junit=ROOT.parent/'tmp/defects4j/framework/projects/lib/junit-4.12-hamcrest-1.3.jar'
    if not junit.is_file():pytest.skip('Defects4J JUnit fixture dependency is not installed')
    source=tmp_path/'CriterionTest.java'
    source.write_text('''public class CriterionTest extends junit.framework.TestCase {
  public static int calculate(int x) { return x - 1; }
  public static void main(String[] args) {
    int actual = (int) calculate(2);
    assertEquals("message", 3, actual);
  }
}
''')
    classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-g','-cp',str(junit),'-d',str(classes),str(source)],check=True)
    failed=subprocess.run(['java','-cp',os.pathsep.join([str(classes),str(junit)]),'CriterionTest'],capture_output=True,text=True)
    assert failed.returncode!=0 and 'AssertionFailedError' in failed.stderr
    index=SourceIndex([str(tmp_path)])
    bundle=build_evidence('fixture',str(tmp_path),[str(tmp_path)],['CriterionTest.calculate(int)'],['CriterionTest.main(java.lang.String[])'],failed.stderr)
    criterion=select_criterion(bundle,index)
    assert criterion['kind']=='assertion_argument'
    result=java_analysis({'operation':'criterion','classpath':os.pathsep.join([str(classes),str(junit)]),'entrypoints':bundle.entrypoints,'criterion':criterion,'exclusions':str(tool_path('wala_exclusions'))},tmp_path/'binding',120)
    assert result['status']=='PASS' and len(result['seeds'])==1
    assert 'assertEquals(Ljava/lang/String;II)V' in result['seeds'][0]
    import re
    operands=re.search(r'> ([0-9,]+) @',result['seeds'][0]).group(1).split(',')
    assert result['seeds'][0].endswith(' v'+operands[2])


def test_bytecode_descriptors_follow_java_name_resolution(tmp_path):
    """Regression: Gson-5 `java.util.*` Date and JacksonDatabind-77 varargs."""
    package=tmp_path/'demo';package.mkdir()
    (package/'Local.java').write_text('package demo; public class Local {}')
    (package/'Uses.java').write_text('''package demo;
import java.text.ParsePosition;
import java.util.*;
public class Uses {
  public static Date parse(String s, ParsePosition p) { return null; }
  public static List<Local> local(Local l, Map<String,Integer> m) { return null; }
  protected void verify(Throwable e, String... matches) {}
  void boxed(Integer i, StringBuilder b, Object... rest) {}
}''')
    methods={m.name:m.bytecode_signature for m in SourceIndex([str(tmp_path)]).methods.values()}
    assert methods['parse']=='demo.Uses.parse(Ljava/lang/String;Ljava/text/ParsePosition;)Ljava/util/Date;'
    assert methods['local']=='demo.Uses.local(Ldemo/Local;Ljava/util/Map;)Ljava/util/List;'
    assert methods['verify']=='demo.Uses.verify(Ljava/lang/Throwable;[Ljava/lang/String;)V'
    assert methods['boxed']=='demo.Uses.boxed(Ljava/lang/Integer;Ljava/lang/StringBuilder;[Ljava/lang/Object;)V'


@pytest.mark.integration
def test_final_test_class_gets_composition_harness_with_setup(tmp_path):
    """Regression: Gson-4 `public final class JsonReaderTest extends TestCase`."""
    from formal_spec.adapters.lifecycle import test_harness
    source=tmp_path/'src';package=source/'demo';package.mkdir(parents=True)
    (package/'FinalTest.java').write_text('''package demo;
public final class FinalTest {
  static StringBuilder log=new StringBuilder();
  protected void setUp() { log.append("setUp,"); }
  public void testValue() { log.append("test"); System.out.print(log); }
}''')
    classes=tmp_path/'classes';classes.mkdir()
    subprocess.run(['javac','-d',str(classes),str(package/'FinalTest.java')],check=True)
    index=SourceIndex([str(source)])
    test=index.lookup_method('demo.FinalTest','testValue')
    harness,entry=test_harness(index,'demo.FinalTest',test,[str(classes)],tmp_path/'lifecycle',dict(os.environ))
    assert entry.startswith('demo.BriefHarness_') and entry.endswith('.__brief_entry()V')
    name=entry.rsplit('.',1)[0]
    runner=tmp_path/'Run.java'
    runner.write_text('public class Run { public static void main(String[] a) throws Throwable { '+name+'.__brief_entry(); } }')
    subprocess.run(['javac','-cp',harness+os.pathsep+str(classes),'-d',str(tmp_path),str(runner)],check=True)
    out=subprocess.run(['java','-cp',str(tmp_path)+os.pathsep+harness+os.pathsep+str(classes),'Run'],capture_output=True,text=True,check=True).stdout
    assert out=='setUp,test'


def test_descriptors_erase_generics_and_keep_c_style_arrays(tmp_path):
    """Regression: Codec-8 `read(byte b[], ...)` and Collections-26 generic varargs."""
    package=tmp_path/'demo';package.mkdir()
    (package/'G.java').write_text('''package demo;
import java.util.*;
public class G<T> {
  public int read(byte b[], int off, int len) { return 0; }
  public static <E> Iterator<E> collated(Comparator<? super E> c, Iterator<? extends E>... its) { return null; }
  public static <E extends Comparable<E>> E max(E a) { return a; }
  public T self(T value, T[] values) { return value; }
}''')
    methods={m.name:m.bytecode_signature for m in SourceIndex([str(tmp_path)]).methods.values()}
    assert methods['read']=='demo.G.read([BII)I'
    assert methods['collated']=='demo.G.collated(Ljava/util/Comparator;[Ljava/util/Iterator;)Ljava/util/Iterator;'
    assert methods['max']=='demo.G.max(Ljava/lang/Comparable;)Ljava/lang/Comparable;'
    assert methods['self']=='demo.G.self(Ljava/lang/Object;[Ljava/lang/Object;)Ljava/lang/Object;'
