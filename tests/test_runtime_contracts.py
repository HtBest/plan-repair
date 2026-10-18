"""Runtime contract checking on a controlled program (javac-based runner)."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from formal_spec.models import EvidenceBundle, FormalSpecBundle, Status
from formal_spec.source import SourceIndex
from formal_spec.validation.runtime import runtime_check, old_type_resolver

TESTS = ['testPositive', 'testZero', 'testLabel', 'testNullLabel']


class JavacRunner:
    """Same interface as Defects4JRunner: copy, compile, test, baseline."""
    def __init__(self, workspace):self.workspace = workspace;self.cached = None
    def copy(self, destination):shutil.copytree(self.workspace, destination)
    def compile(self, directory):
        classes = directory / 'classes';classes.mkdir(exist_ok=True)
        proc = subprocess.run(['javac', '-source', '8', '-target', '8', '-nowarn', '-d', str(classes)] + [str(p) for p in (directory / 'src/demo').glob('*.java')], capture_output=True, text=True)
        return proc.returncode == 0, proc.stderr
    def test(self, directory, extra_env=None):
        env = dict(os.environ);env.update(extra_env or {})
        failing, executed = set(), set()
        for test in TESTS:
            proc = subprocess.run(['java', '-cp', str(directory / 'classes'), 'demo.Main', test], env=env)
            executed.add('demo.CalcTest::' + test)
            if proc.returncode:failing.add('demo.CalcTest::' + test)
        return failing, executed
    def baseline(self, output):
        if self.cached is None:
            copy = output / 'baseline';self.copy(copy);self.compile(copy)
            failing, executed = self.test(copy)
            names = output / 'executed.txt';names.write_text(''.join(t.replace('::', '#') + '\n' for t in executed))
            self.cached = {'failing': failing, 'executed': executed, 'names_file': names}
        return self.cached


@pytest.fixture
def program(tmp_path):
    source = tmp_path / 'ws/src/demo';source.mkdir(parents=True)
    (source / 'Calc.java').write_text('''package demo;
public class Calc {
  private int total;
  /** Adds x to the running total and returns twice x, plus one when x is positive. */
  public int add(int x) { total += x; int v = x * 2; if (x > 0) v += 1; return v - 1; }
  public int total() { return total; }
}''')
    (source / 'CalcTest.java').write_text('''package demo;
public class CalcTest {
  public static void testPositive() { if (new Calc().add(2) != 5) throw new AssertionError("expected 5"); }
  public static void testZero() { if (new Calc().add(0) != -1) throw new AssertionError("zero"); }
  public static void testLabel() { new Calc().total(); }
  public static void testNullLabel() { }
}''')
    (source / 'Main.java').write_text('''package demo;
public class Main { public static void main(String[] a) throws Exception {
  try { CalcTest.class.getMethod(a[0]).invoke(null); } catch (java.lang.reflect.InvocationTargetException e) { System.exit(1); } } }''')
    workspace = tmp_path / 'ws'
    bundle = EvidenceBundle('demo', str(workspace), [str(workspace / 'src')], ['demo.Calc.add(int)'], [], metadata={'triggers': ['demo.CalcTest::testPositive']})
    return bundle, JavacRunner(workspace), tmp_path


def spec(*clauses):
    return FormalSpecBundle.from_dict({'required_requirements': ['r'], 'behaviors': [{'id': 'b', 'method': 'demo.Calc.add(int)', 'kind': 'normal_behavior',
        'clauses': [dict(id='c%d' % i, kind=k, expression=e, evidence_ids=['d'], requirement_id='r') for i, (k, e) in enumerate(clauses)]}]})


@pytest.mark.integration
@pytest.mark.parametrize('name,clauses,expected', [
    ('correct', [('requires', 'x > 0'), ('ensures', r'\result == 2 * x + 1')], {'c0': 'PASS', 'c1': 'PASS', 'runtime_bug_detection': 'PASS'}),
    ('old_state', [('ensures', r'total == \old(total) + x'), ('ensures', r'x > 0 ? \result == 2 * x + 1 : \result == 2 * x - 1')], {'c0': 'PASS', 'c1': 'PASS', 'runtime_bug_detection': 'PASS'}),
    ('contradicts_passing_test', [('ensures', r'\result == 2 * x + 1')], {'c0': 'FAIL'}),
    ('excludes_failure', [('requires', 'x < 0'), ('ensures', r'\result == 2 * x - 1')], {'runtime_bug_detection': 'FAIL'}),
    ('too_weak', [('ensures', r'\result >= -1')], {'c0': 'PASS', 'runtime_bug_detection': 'FAIL'}),
    ('undefined', [('ensures', r'\result == 10 / (x - 2) || x == 0')], {'c0': 'FAIL'}),
    ('quantifier', [('ensures', r'(\forall int i; 0 <= i && i < x; \result > 2 * i + 2)')], {'c0': 'PASS', 'runtime_bug_detection': 'PASS'}),
])
def test_runtime_verdicts(program, name, clauses, expected):
    bundle, runner, tmp = program
    index = SourceIndex(bundle.source_roots)
    resolve = old_type_resolver(bundle)
    checks = runtime_check(spec(*clauses), bundle, index, runner, tmp / ('out-' + name), lambda m, ex: resolve(m, ex, tmp / 'types'))
    found = {(c.clause_id if c.check == 'runtime_check' else c.check): c.status.value for c in checks}
    assert {k: found.get(k) for k in expected} == expected, [(c.clause_id, c.check, c.status, c.reason) for c in checks]
    assert '__BRIEF' not in (Path(bundle.workspace) / 'src/demo/Calc.java').read_text()


def test_generator_handles_zero_argument_calls_in_quantified_old():
    """Regression: Mockito-28 crashed with 'NoneType' has no attribute 'data'."""
    from formal_spec.validation.expressions import parse
    from formal_spec.validation.runtime import Generator, Unsupported
    Generator('L').gen(parse(r'(\forall int i; 0 <= i && i < a.size(); a.get(i).isEmpty() == \old(a.size() > 0))'))
    with pytest.raises(Unsupported, match='quantified variable'):
        Generator('L').gen(parse(r'(\forall int i; 0 <= i && i < a.size(); a.get(i) == \old(a.get(i).hashCode()))'))
