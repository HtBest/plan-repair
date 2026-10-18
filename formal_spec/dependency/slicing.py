from __future__ import annotations

import os
from pathlib import Path
import re

from ..models import DependencySlice, EvidenceBundle
from ..source import SourceIndex, walk
from ..tools import java_analysis,tool_path


ASSERTIONS=('assertEquals','assertArrayEquals','assertTrue','assertFalse','assertNull','assertNotNull','assertSame','assertNotSame')


def select_criterion(bundle: EvidenceBundle, index: SourceIndex, skip: int = 0) -> dict:
    """Failure criterion; `skip` moves an exception criterion to outer frames."""
    # The first project-code frame is the innermost frame nearest the failure.
    assertion = bool(re.search(r'Assertion(?:Failed)?Error|ComparisonFailure|junit.*Assertion', bundle.stacktrace))
    # Java prints a wrapper's stack before its causes. Start with the deepest
    # cause so an INTERNAL COMPILER ERROR is located at its origin, not wrapper.
    sections=re.split(r'(?m)^Caused by:\s*',bundle.stacktrace)
    frames=[]
    for section in reversed(sections):
        frames.extend(re.findall(r'\bat\s+([\w.$]+)\.([\w$<>]+)\(([^:()]+):(\d+)\)',section))
    for owner,name,file,line in frames:
        method = index.at(file,int(line),owner)
        if method is None: continue
        if assertion:
            # Use the return of the project call that produced a checked value.
            matches = bundle.metadata.get('assertion_criteria') or [x.criterion for x in bundle.expectations if x.expected_exception is None and x.criterion]
            matches=[x for x in matches if x.get('evidence_id','').endswith(':'+str(line)) and x.get('evidence_id','').startswith('test:'+method.signature+':')]
            if len(matches) == 1:
                return dict(matches[0])
            if not matches:
                # The failing assertion can be inside an inherited test helper
                # that was not the trigger method. Bind its exact JUnit overload
                # in bytecode; arguments need not be statically evaluable here.
                assertions=[]
                for node in walk(method.node):
                    if node.type!='method_invocation' or not node.start_point.row+1<=int(line)<=node.end_point.row+1:continue
                    identifier=node.child_by_field_name('name')
                    called=method.data[identifier.start_byte:identifier.end_byte].decode() if identifier else ''
                    if called in ASSERTIONS+('fail',):
                        assertions.append(called)
                if len(assertions)==1:
                    called=assertions[0]
                    return {'method':method.bytecode_signature,'line':int(line),
                            ('failure_call' if called=='fail' else 'assertion'):called,
                            'kind':'assertion_failure' if called=='fail' else 'assertion_argument',
                            'evidence_id':f'test:{method.signature}:{line}'}
            raise ValueError('Assertion value cannot be resolved unambiguously')
        if skip:
            skip-=1;continue
        return {"method":method.bytecode_signature,"line":int(line),"kind":"exception"}
    explicit = bundle.metadata.get('criterion')
    if explicit: return dict(explicit)
    raise ValueError('No reliable failure criterion available')


def prune_coverage(slice_: DependencySlice, covered: list[str]) -> DependencySlice:
    allowed = set(covered)
    before = len(slice_.nodes)
    slice_.nodes = [n for n in slice_.nodes if n['method'] in allowed]
    ids = {n['id'] for n in slice_.nodes}
    slice_.edges = [e for e in slice_.edges if e['from'] in ids and e['to'] in ids]
    slice_.coverage = sorted(allowed)
    if before and not slice_.nodes:
        slice_.status = 'UNKNOWN'
        slice_.unknowns.append('Coverage removed every slice node; check class/source versions')
    return slice_


def extract_slice(bundle: EvidenceBundle, covered: list[str] | None, output: Path, timeout: int = 180) -> DependencySlice:
    criterion = {}
    try:
        index = SourceIndex(bundle.source_roots)
        criterion = select_criterion(bundle,index)
        request = {"operation":"slice","classpath":os.pathsep.join(bundle.classpath + bundle.test_classpath),"entrypoints":bundle.entrypoints,"criterion":criterion,'java':bundle.metadata.get('analysis_java'),'exclusions':str(tool_path('wala_exclusions')),'call_graph':os.environ.get('FORMAL_SPEC_CALL_GRAPH','zero-one CFA'),'heap_model':os.environ.get('FORMAL_SPEC_HEAP_MODEL','type-field')}
        request['slice_algorithm']=os.environ.get('FORMAL_SPEC_SLICE_ALGORITHM','graph-reachability')
        request['heap_flow']=os.environ.get('FORMAL_SPEC_HEAP_FLOW','flow-insensitive')
        request['reflection']=os.environ.get('FORMAL_SPEC_REFLECTION','NONE')
        try:
            data = java_analysis(request,output,timeout)
        except RuntimeError as exc:
            # Reflection/bytecode-generated dispatch (e.g. CGLIB proxies) can hide
            # the producing call or the whole failing method from the static call
            # graph; root the methods this test actually executed and retry.
            retryable=('Value-producing call has no resolved target','No statement matches slice criterion')
            if covered is None or request['heap_flow']!='flow-insensitive' or not any(r in str(exc) for r in retryable):raise
            request['coverage_entrypoints']=sorted(covered)
            try:data=java_analysis(request,output/'coverage-dispatch',timeout)
            except RuntimeError as rooted:
                # An exception frame whose method has no analyzable call-graph
                # node (abstract receiver allocated only by generated code) moves
                # to the next outer project frame of the same stack trace.
                if criterion.get('kind')!='exception' or 'No statement matches slice criterion' not in str(rooted):raise
                for depth in range(1,6):
                    try:outer=select_criterion(bundle,index,depth)
                    except ValueError:raise rooted
                    request['criterion']=outer
                    try:data=java_analysis(request,output/('coverage-dispatch-frame'+str(depth)),timeout)
                    except RuntimeError as again:
                        if 'No statement matches slice criterion' in str(again):continue
                        raise
                    criterion=outer;criterion['skipped_inner_frames']=depth;break
                else:raise rooted
        result = DependencySlice(**data)
        if criterion.get('skipped_inner_frames'):
            result.criterion=criterion
            result.configuration['criterion_note']='Innermost project frame(s) lacked an analyzable call-graph node; sliced from outer frame '+str(criterion['skipped_inner_frames'])
        if covered is None:
            result.status = 'UNKNOWN'
            result.unknowns.append('Failing-test dynamic coverage unavailable')
            return result
        result=prune_coverage(result,covered)
        targets={index.bytecode(m) for m in bundle.methods}
        if targets.intersection(covered) and not targets.intersection(n['method'] for n in result.nodes):
            # Retry without losing the original lifecycle. Actual executed
            # methods may be instantiated through reflection invisible to the
            # initial call graph. Root their bytecode and connect every compatible
            # missing dispatch with conservative parameter/return/control edges.
            if request['heap_flow']=='flow-insensitive':
                request['coverage_entrypoints']=sorted(covered)
                data=java_analysis(request,output/'coverage-dispatch',timeout)
                result=prune_coverage(DependencySlice(**data),covered)
            if not targets.intersection(n['method'] for n in result.nodes):
                result.status='UNKNOWN';result.unknowns.append('Executed target methods are missing from the slice; check test lifecycle and dispatch')
        return result
    except Exception as exc:
        return DependencySlice(criterion,unknowns=[str(exc)],status='UNKNOWN')
