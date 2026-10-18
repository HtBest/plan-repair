from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import uuid

from ..models import EvidenceBundle
from ..source import SourceIndex, build_evidence
from ..dependency.coverage import collect_coverage
from ..dependency.slicing import extract_slice
from ..tools import ROOT,tool_path
from ..pipeline import save
from ..models import to_dict
from ..process import run_process
from .lifecycle import test_harness


def d4j_env() -> dict:
    env=dict(os.environ)
    cache=ROOT.parent/'tmp/runtime-cache';cache.mkdir(parents=True,exist_ok=True)
    for name,relative in [('GRADLE_USER_HOME','gradle'),('TIKTOKEN_CACHE_DIR','tiktoken'),('HF_HOME','huggingface')]:
        env.setdefault(name,str(cache/relative))
    perl=ROOT.parent/'tmp/perl5/lib/perl5'
    if perl.is_dir():env['PERL5LIB']=str(perl)+(':'+env['PERL5LIB'] if env.get('PERL5LIB') else '')
    java_home=env.get('FORMAL_SPEC_D4J_JAVA_HOME') or env.get('JAVA_HOME')
    if not java_home:
        local=Path('/Library/Java/JavaVirtualMachines/temurin-11.jdk/Contents/Home')
        if local.is_dir():java_home=str(local)
    if java_home:
        env['JAVA_HOME']=java_home
        env['PATH']=str(Path(java_home)/'bin')+os.pathsep+env.get('PATH','')
    local_tools=ROOT.parent/'tmp/tools'
    if (local_tools/'svn').is_file():env['PATH']=str(local_tools)+os.pathsep+env.get('PATH','')
    return env


def command(args: list[str],cwd: Path,timeout=600) -> subprocess.CompletedProcess:
    return run_process([str(tool_path('defects4j'))]+args,cwd=cwd,env=d4j_env(),timeout=timeout)


def export(workspace: Path,name: str) -> str:
    result=command(['export','-p',name],workspace)
    if result.returncode:raise RuntimeError('Defects4J export '+name+': '+result.stderr)
    return result.stdout.strip()


def prepare(project: str,bug: str,workspace: Path,output: Path,checkout=False):
    if checkout:
        if workspace.exists():raise ValueError('Checkout path already exists: '+str(workspace))
        workspace.parent.mkdir(parents=True,exist_ok=True)
        proc=command(['checkout','-p',project,'-v',str(bug)+'b','-w',str(workspace)],workspace.parent)
        if proc.returncode:raise RuntimeError(proc.stderr)
    compiled=command(['compile'],workspace)
    if compiled.returncode:raise RuntimeError('Compilation failed: '+compiled.stderr[-4000:])
    source_root=workspace/export(workspace,'dir.src.classes')
    test_root=workspace/export(workspace,'dir.src.tests')
    binary_root=workspace/export(workspace,'dir.bin.classes')
    test_binary=workspace/export(workspace,'dir.bin.tests')
    cp=export(workspace,'cp.test').split(os.pathsep)
    cp=[str((workspace/x).resolve()) if not Path(x).is_absolute() else x for x in cp if x]
    cp=list(dict.fromkeys([str(binary_root.resolve()),str(test_binary.resolve())]+cp))
    triggers=[s for s in export(workspace,'tests.trigger').splitlines() if s]
    index=SourceIndex([str(source_root),str(test_root)])
    metadata_path=tool_path('defects4j').parents[3]/'buggy-lines'/f'{project}-{bug}.buggy.lines'
    if not metadata_path.is_file():metadata_path=ROOT/'data/buggy-lines'/f'{project}-{bug}.buggy.lines'
    targets=set();outside=[]
    for raw in metadata_path.read_text().splitlines():
        fields=raw.split('#')
        if len(fields)<2:continue
        method=index.at(fields[0],int(fields[1]))
        if method:targets.add(method.signature)
        else:outside.append((fields[0],int(fields[1])))
    initializer_targets=index.field_readers_for_lines(outside) if outside else set()
    if not targets and initializer_targets:
        # A buggy initializer or field declaration has no method contract of its
        # own; its observable behavior is through the methods that read the
        # fields it writes. Target those, and record the mapping.
        targets=initializer_targets
    if not targets:raise RuntimeError('Buggy lines are outside every method and no method reads the fields they write; method-level contracts unsupported: '+', '.join(f+':'+str(l) for f,l in outside))
    slices=[];bundles=[];records=[]
    output.mkdir(parents=True,exist_ok=True)
    for trigger in triggers:
        cls,name=trigger.split('::')
        test_method=index.lookup_method(cls,name)
        if test_method is None:raise RuntimeError('Trigger method unresolved: '+trigger)
        # Coverage collection inherits the same project-local Perl/JDK setup.
        covered,record=collect_coverage([str(tool_path('defects4j')),'test','-t',trigger],workspace,[str(binary_root),str(test_binary)],output/('coverage-'+uuid.uuid4().hex),env=d4j_env())
        trace_path=workspace/'failing_tests'
        trace=trace_path.read_text(errors='replace') if trace_path.exists() else ''
        # JaCoCo records a method only after it reaches a probe, so a frame that
        # threw before its first probe is missing. Project frames in this run's
        # own stack trace executed by definition; add and record them.
        if record['status']=='PASS':
            frames=set()
            for owner,name,file,line in re.findall(r'\bat\s+([\w.$]+)\.([\w$<>]+)\(([^:()]+):(\d+)\)',trace):
                method=index.at(file,int(line),owner)
                if method is not None:frames.add(method.bytecode_signature)
            added=sorted(frames-set(covered))
            covered=sorted(set(covered)|frames);record['stack_frames_added']=added
        bundle=build_evidence(f'{project}-{bug}',str(workspace),[str(source_root),str(test_root)],sorted(targets),[test_method.signature],trace,cp)
        bundle.metadata['analysis_java']=str(Path(d4j_env()['JAVA_HOME'])/'bin/java') if d4j_env().get('JAVA_HOME') else 'java'
        bundle.metadata['trigger']=trigger
        if initializer_targets and targets==initializer_targets:bundle.metadata['target_mapping']='Buggy lines in initializer/field declarations '+str(outside)+'; targets are methods of the same class reading the written fields'
        bundle.metadata['coverage_record']=record
        bundle.test_classpath=[str(test_binary)]
        try:
            harness_path,entry=test_harness(index,cls,test_method,cp,output/('lifecycle-'+uuid.uuid4().hex),d4j_env())
            bundle.classpath=[harness_path]+bundle.classpath
            bundle.entrypoints=[entry]
            bundle.metadata['static_lifecycle']='Explicit JUnit 3/4 setup harness; unsupported runners are rejected'
        except Exception as exc:
            bundle.metadata['lifecycle_error']=str(exc)
        slices.append(extract_slice(bundle,covered if record['status']=='PASS' else None,output))
        if bundle.metadata.get('lifecycle_error'):
            slices[-1].status='UNKNOWN';slices[-1].unknowns.append(bundle.metadata['lifecycle_error'])
        save(output/('test-'+str(len(bundles))) / 'evidence.json',to_dict(bundle))
        save(output/('test-'+str(len(bundles))) / 'dependencies.json',to_dict(slices[-1]))
        bundles.append(bundle);records.append(record)
    if not bundles:raise RuntimeError('No trigger tests available')
    bundle=bundles[0]
    seen={e.id for e in bundle.evidence}
    for extra in bundles[1:]:
        bundle.evidence.extend(e for e in extra.evidence if e.id not in seen);seen.update(e.id for e in extra.evidence)
        bundle.expectations.extend(extra.expectations);bundle.entrypoints.extend(extra.entrypoints)
        bundle.classpath=list(dict.fromkeys(bundle.classpath+extra.classpath))
    bundle.metadata['per_test']=[{'trigger':triggers[i],'artifact_dir':str(output/('test-'+str(i))),'status':slices[i].status} for i in range(len(bundles))]
    # Keep per-test graphs separate; prefix IDs before combining them.
    from ..models import DependencySlice
    combined=DependencySlice({'per_test':[s.criterion for s in slices]},status='PASS')
    for i,slice_ in enumerate(slices):
        combined.configuration['test'+str(i)]=slice_.configuration
        prefix=f't{i}:'
        combined.nodes.extend({**n,'id':prefix+n['id'],'trigger':triggers[i]} for n in slice_.nodes)
        combined.edges.extend({**e,'from':prefix+e['from'],'to':prefix+e['to']} for e in slice_.edges)
        combined.coverage.extend(slice_.coverage);combined.unknowns.extend(slice_.unknowns)
        if slice_.status!='PASS':combined.status='UNKNOWN'
    combined.coverage=sorted(set(combined.coverage))
    save(output/'evidence.json',to_dict(bundle));save(output/'dependencies.json',to_dict(combined));save(output/'coverage-summary.json',records)
    return bundle,combined
