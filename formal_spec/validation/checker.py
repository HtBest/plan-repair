from __future__ import annotations

from dataclasses import asdict
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import hashlib
from typing import Callable

from lark import Tree, Token

from ..models import Check, Status, FormalSpecBundle, EvidenceBundle, DependencySlice, ValidationReport
from ..source import SourceIndex,walk,PARSER
from ..tools import java_analysis, tool_path
from ..rendering import jml_contract
from .expressions import parse, evaluate, UnknownValue


def exception_matches(actual, declared, index):
    parents = {'java.lang.Throwable': None, 'java.lang.Exception': 'java.lang.Throwable',
        'java.lang.RuntimeException': 'java.lang.Exception', 'java.lang.IllegalArgumentException': 'java.lang.RuntimeException',
        'java.lang.NullPointerException': 'java.lang.RuntimeException', 'java.lang.IllegalStateException': 'java.lang.RuntimeException',
        'java.lang.IndexOutOfBoundsException': 'java.lang.RuntimeException', 'java.lang.ArrayIndexOutOfBoundsException': 'java.lang.IndexOutOfBoundsException',
        'java.io.IOException': 'java.lang.Exception', 'java.io.FileNotFoundException': 'java.io.IOException', 'java.io.EOFException': 'java.io.IOException'}
    parents.update(index.parents);seen=set()
    while actual and actual not in seen:
        if actual==declared:return True
        if actual not in parents:return None
        seen.add(actual);actual=parents[actual]
    return False


def outcome_status(behavior, test, index):
    if test.expected_exception is None:
        return Status.FAIL if behavior.kind=='exceptional_behavior' else Status.PASS
    if behavior.kind=='normal_behavior':return Status.FAIL
    matches=[exception_matches(test.expected_exception,c.exception_type,index) for c in behavior.clauses if c.kind=='signals']
    if True in matches:return Status.PASS
    return Status.UNKNOWN if None in matches else Status.FAIL


def java_type(tree) -> str:
    if isinstance(tree,Token):return str(tree).strip('() \t')
    parts=[];dims=''
    for child in tree.children:
        if isinstance(child,Token):parts.append(str(child))
        elif str(child.data)=='qualified':parts.append('.'.join(str(x) for x in child.children))
        elif str(child.data)=='dims':dims='[]'*max(1,len(child.children))
    return ''.join(parts)+dims


def java_expression(tree: Tree | Token, declarations: list[str] | None = None) -> str:
    """Java text for symbol/type resolution of a parsed contract expression.

    JML-only constructs map to Java that resolves the same names and types:
    quantifier variables become declared locals (collected in `declarations`),
    <==> becomes boolean equality and \\nonnullelements keeps its array operand.
    """
    declarations=[] if declarations is None else declarations
    if isinstance(tree, Token): return str(tree)
    tag=str(tree.data); c=tree.children
    recur=lambda x:java_expression(x,declarations)
    if tag=='result': return '__brief_result'
    if tag=='old': return '('+recur(c[0])+')'
    if tag in ('number','string','identifier','char'): return str(c[0])
    if tag in ('true','false','null','this'): return tag
    if tag in ('signed','negation','complement'): return '('+str(c[0])+recur(c[1])+')'
    if tag=='ternary': return '(('+recur(c[0])+') ? ('+recur(c[1])+') : ('+recur(c[2])+'))'
    if tag=='equivalence': return '(('+recur(c[0])+') == ('+recur(c[2])+'))'
    if tag=='cast': return '(('+java_type(c[0])+') '+recur(c[1])+')'
    if tag=='instanceof': return '('+recur(c[0])+' instanceof '+java_type(c[1])+')'
    if tag=='nonnullelements': return '(('+recur(c[0])+') != null)'
    if tag=='quantified':
        variable=str(c[2])
        if any(d.split('=')[0].split()[-1]==variable for d in declarations):raise ValueError('Quantified variable '+variable+' is reused; use distinct names')
        kind=java_type(c[1])
        declarations.append(kind+' '+variable+' = '+('false' if kind=='boolean' else ('null' if kind not in ('byte','short','char','int','long','float','double') else '0'))+';')
        return '(('+recur(c[3])+') && ('+recur(c[4])+'))'
    if tag=='postfix':
        result=recur(c[0])
        for part in c[1:]:
            if part.data=='member': result+='.'+str(part.children[0])
            elif part.data=='index': result+='['+recur(part.children[0])+']'
            elif part.data=='call':
                arguments=part.children[0] if part.children and part.children[0] is not None else None
                result+='('+(','.join(recur(x) for x in arguments.children) if arguments else '')+')'
        return result
    if tag=='implication' and len(c)==3: return '(!('+recur(c[0])+') || ('+recur(c[2])+'))'
    return '('+' '.join(recur(x) for x in c)+')'


def openjml_check(spec: FormalSpecBundle,bundle: EvidenceBundle,index: SourceIndex,output: Path) -> tuple[Status,str]:
    executable=tool_path('openjml')
    if not executable.is_file(): return Status.UNKNOWN,'OpenJML is not installed'
    output.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='openjml-',dir=output) as tmp:
        dest=Path(tmp)
        insertions={}
        for behavior in spec.behaviors:
            if behavior.method not in index.methods: return Status.FAIL,'Target method not found'
            method=index.methods[behavior.method]
            insertions.setdefault(method.file,{}).setdefault(method.declaration_byte,[]).append(behavior)
        files=[];sources=[];contract_lines=[]
        for source,positions in insertions.items():
            data=Path(source).read_bytes()
            original_hash=hashlib.sha256(data).hexdigest()
            # --check is a specification syntax/type check, not verification of
            # the buggy method bodies against bundled library implementation
            # obligations. Erase method bodies while retaining declarations,
            # fields, constructors and annotations. Symbol/purity analysis below
            # still uses the original source and traverses actual callees.
            tree=PARSER.parse(data);bodies=[]
            for node in walk(tree.root_node):
                if node.type!='method_declaration':continue
                body=node.child_by_field_name('body')
                if body is None:continue
                if any(start<=body.start_byte<end for start,end in bodies):continue
                bodies.append((body.start_byte,body.end_byte))
            # (start,end,priority,text): at one offset the contract (priority 0)
            # must precede an inserted modifier, so apply higher priority first.
            edits=[(start,end,0,b'{ throw null; }') for start,end in bodies]
            # Ordinary project comments starting with '@' (e.g. Lang's
            # "//@Immutable") are JML annotations to OpenJML. Only the inserted
            # contract is JML here: turn '//@' / '/*@' into plain comments.
            for node in walk(tree.root_node):
                if node.type in ('line_comment','block_comment') and data[node.start_byte+2:node.start_byte+3]==b'@':
                    if not any(start<=node.start_byte<end for start,end in bodies):
                        edits.append((node.start_byte+2,node.start_byte+3,2,b' '))
            # JML's standard spec_public modifier lets a public contract name
            # non-public fields/methods; it changes only specification
            # visibility in this checked copy, never the program or its purity.
            for node in walk(tree.root_node):
                if node.type not in ('field_declaration','method_declaration') or node.parent is None or node.parent.parent is None:continue
                if node.parent.parent.type not in ('class_declaration','enum_declaration'):continue
                modifiers=next((c for c in node.children if c.type=='modifiers'),None)
                words=data[modifiers.start_byte:modifiers.end_byte].decode(errors='replace') if modifiers else ''
                if re.search(r'\bpublic\b',words):continue
                at=modifiers.end_byte if modifiers else node.start_byte
                edits.append((at,at,1,b' /*@ spec_public @*/ '))
            for offset,behaviors in positions.items():
                method=index.methods[behaviors[0].method]
                modifier=re.search(r'\b(public|protected|private)\b',method.source.split('{',1)[0])
                visibility=modifier.group(1) if modifier else ''
                edits.append((offset,offset,0,(jml_contract(behaviors,visibility)+'\n').encode()))
            for start,end,_,replacement in sorted(edits,key=lambda e:(e[0],e[2]),reverse=True):data=data[:start]+replacement+data[end:]
            # Lines of the inserted contracts, to tell contract diagnostics
            # from OpenJML's diagnostics on unrelated project code.
            text_checked=data.decode(errors='replace');cursor=0
            for offset,behaviors in positions.items():
                block=jml_contract(behaviors,re.search(r'\b(public|protected|private)\b',index.methods[behaviors[0].method].source.split('{',1)[0]).group(1) if re.search(r'\b(public|protected|private)\b',index.methods[behaviors[0].method].source.split('{',1)[0]) else '')
                at=text_checked.find(block,cursor)
                if at>=0:
                    first=text_checked.count('\n',0,at)+1
                    contract_lines.append((None,first,first+block.count('\n')));cursor=at+len(block)
            relative=None
            for root in bundle.source_roots:
                try: relative=Path(source).relative_to(Path(root).resolve());break
                except ValueError: pass
            target=dest/(relative or Path(source).name)
            target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(data);files.append(str(target))
            contract_lines[:]=[(str(target) if f is None else f,a,b) for f,a,b in contract_lines]
            sources.append({'source':source,'original_sha256':original_hash,'checked_sha256':hashlib.sha256(data).hexdigest(),'erased_method_bodies':len(bodies)})
        # OpenJML's bundled JDK patches jdk.compiler with its own copy of Gson
        # (exported as com.google.gson.*); limiting resolution to java.se keeps
        # that private copy from shadowing the project's sources.
        extra=os.environ.get('FORMAL_SPEC_OPENJML_ARGS','--limit-modules java.se').split()
        cmd=[str(executable),'--check','--spec-math=bigint',*extra,'--source-path',os.pathsep.join([str(dest)]+bundle.source_roots)]
        # Project types come from source; compiled project/test class
        # directories alongside them make OpenJML compare binary and source
        # declarations (spurious "Initializer does not match compiled value",
        # package-private access errors). Pass only library archives.
        libraries=[entry for entry in bundle.classpath if entry.endswith('.jar')]
        if libraries: cmd+=['--class-path',os.pathsep.join(libraries)]
        cmd+=files
        try:
            proc=subprocess.run(cmd,capture_output=True,text=True,timeout=120)
        except (OSError,subprocess.TimeoutExpired) as exc:return Status.UNKNOWN,str(exc)
        text=proc.stdout+'\n'+proc.stderr
        (output/'openjml-check.txt').write_text(text)
        from ..pipeline import save
        save(output/'openjml-context.json',{'scope':'Specification syntax/types in declaration-preserving body-erased source; original source checked separately for symbols and purity','command':cmd,'returncode':proc.returncode,'sources':sources})
        if proc.returncode==0:return Status.PASS,text[-5000:]
        # A contract error is a diagnostic located in an inserted contract.
        # Errors only in unmodified project code, or an OpenJML internal crash,
        # mean OpenJML could not type-check this project: a tool limitation,
        # reported as UNKNOWN (JavaParser symbol/type checks still apply).
        # Each diagnostic with its source excerpt and symbol/location details.
        located=[(m.group(1),int(m.group(2)),m.group(0)) for m in re.finditer(r'(?m)^(\S+\.java):(\d+): error: .*(?:\n(?!\S+\.java:\d+: ).*){0,4}',text)]
        def in_contract(file,line):return any(Path(file).resolve()==Path(f).resolve() and a<=line<=b for f,a,b in contract_lines)
        contract_errors=[t for f,l,t in located if in_contract(f,l)]
        if contract_errors:return Status.FAIL,'\n'.join(contract_errors)[-5000:]
        return Status.UNKNOWN,'OPENJML_TOOL_LIMITATION: OpenJML reported no error in the contract but could not process project code ('+('internal crash' if 'catastrophic JML internal error' in text else str(len(located))+' error(s) outside the contract')+'): '+('\n'.join(t for _,_,t in located[:5]) or text[-1500:])


# Library methods OpenJML's bundled JML specifications declare pure (see
# scripts/build_jml_purity.py and jml-pure-methods.json for provenance).
JML_PURE_METHODS=(Path(__file__).resolve().parents[1]/'jml-pure-methods.txt').read_text().split('\n')


# Checks recording incomplete *evidence* rather than a property of the contract.
# They are reported with every result but do not on their own block acceptance
# once the contract has been executed against the project's own tests:
#   dependency_semantics - unmodelled library calls on the selected slice paths
#   test_mapping/test_expectation UNKNOWN - static extraction of a test's
#       expected value failed; the runtime check executes those tests instead.
EVIDENCE_LIMITS={'dependency_semantics','test_mapping'}
#   jml_syntax_types UNKNOWN with OPENJML_TOOL_LIMITATION - OpenJML could not
#       process unrelated project code; accepted only if the JavaParser symbol
#       and type check passed for every clause (checked in acceptance()).


def acceptance(checks,runtime_ran):
    """FAIL always blocks; UNKNOWN blocks unless it is an evidence limitation
    that the runtime check supersedes (it must have run and produced a verdict)."""
    symbols_ok=any(c.check=='symbols' for c in checks) and all(c.status==Status.PASS for c in checks if c.check=='symbols')
    for c in checks:
        if c.status==Status.FAIL:return False
        if c.status!=Status.UNKNOWN:continue
        if runtime_ran and (c.check in EVIDENCE_LIMITS or (c.check=='test_expectation' and c.reason.startswith('Test state unavailable'))):continue
        if runtime_ran and c.check=='jml_syntax_types' and c.reason.startswith('OPENJML_TOOL_LIMITATION') and symbols_ok:continue
        return False
    return bool(checks)


def validate(spec: FormalSpecBundle,bundle: EvidenceBundle,dependency: DependencySlice,output: Path,reviewer: Callable | None = None,pure_allowlist: list[str] | None = None,skip_review: bool=False,skip_expectations: bool=False,skip_dependencies: bool=False,runner=None,skip_runtime: bool=False) -> ValidationReport:
    index=SourceIndex(bundle.source_roots)
    pure_allowlist=[m for m in JML_PURE_METHODS if m]+list(pure_allowlist or [])
    unoverridden=index.unoverridden();overrides=index.overrides()
    checks=[]; parsed={}
    evidence_ids={e.id for e in bundle.evidence}
    all_clauses=[c for b in spec.behaviors for c in b.clauses]
    if skip_dependencies:
        checks.append(Check('bundle','dependency_analysis',Status.NOT_APPLICABLE,'Explicit ablation'))
    elif dependency.status!='PASS':checks.append(Check('bundle','dependency_analysis',Status.UNKNOWN,'Dependency extraction is incomplete'))
    if not skip_dependencies:
        configurations=[dependency.configuration]+[v for v in dependency.configuration.values() if isinstance(v,dict)]
        unresolved=sorted({call for config in configurations for call in config.get('unresolved_in_slice',[])})
        if unresolved:checks.append(Check('bundle','dependency_semantics',Status.UNKNOWN,'Unresolved calls on the selected dependence paths: '+'; '.join(unresolved)))
    if not skip_expectations:
        for t in bundle.expectations:
            if t.status!='RESOLVED':checks.append(Check('bundle','test_mapping',Status.UNKNOWN,'Cannot recover test expectation: '+t.id+(' — '+t.unknown_reason if t.unknown_reason else '')))
    for behavior in spec.behaviors:
        for clause in behavior.clauses:
            if not set(clause.evidence_ids)<=evidence_ids:
                checks.append(Check(clause.id,'evidence_references',Status.FAIL,'Evidence ID not supplied'))
            else: checks.append(Check(clause.id,'evidence_references',Status.PASS))
            try:
                if clause.kind=='assignable':
                    if clause.expression not in (r'\nothing',r'\everything'):
                        raise ValueError('Only explicit frame constants are supported in version 1')
                else:
                    tree=parse(clause.expression)
                    java_expression(tree)
                    if behavior.method in index.methods and index.methods[behavior.method].return_type=='void' and r'\result' in clause.expression:
                        raise ValueError('Void method has no result')
                    if clause.kind=='requires' and (r'\result' in clause.expression or r'\old' in clause.expression):
                        raise ValueError('requires cannot use a post-state result or old marker')
                    if clause.kind=='signals' and not clause.exception_type:raise ValueError('signals requires an exception type')
                    if behavior.kind=='normal_behavior' and clause.kind=='signals':raise ValueError('signals in normal behavior')
                    if behavior.kind=='exceptional_behavior' and clause.kind=='ensures':raise ValueError('ensures in exceptional behavior')
                    parsed[clause.id]=tree
                checks.append(Check(clause.id,'subset_syntax',Status.PASS))
            except Exception as exc:
                hint=' Hint: write \\result and \\old with a single backslash in the expression text (JSON-escaped once).' if '\\\\' in clause.expression else ''
                checks.append(Check(clause.id,'subset_syntax',Status.FAIL,str(exc)[:1200]+hint))
    jml_status,reason=openjml_check(spec,bundle,index,output)
    for clause in all_clauses:checks.append(Check(clause.id,'jml_syntax_types',jml_status,reason))
    for behavior in spec.behaviors:
        method=index.methods.get(behavior.method)
        if method is None:
            for c in behavior.clauses:checks.append(Check(c.id,'symbols',Status.FAIL,'Target method does not exist'))
            continue
        clauses=[]
        for c in behavior.clauses:
            if c.id not in parsed:continue
            declarations=[]
            clauses.append({'id':c.id,'java_expression':java_expression(parsed[c.id],declarations),'declarations':declarations,'exception_type':c.exception_type})
        request={'operation':'symbols','file':method.file,'method':method.signature,'source_roots':bundle.source_roots,'classpath':bundle.classpath,'pure_allowlist':pure_allowlist or [],'unoverridden':sorted(unoverridden),'overrides':overrides,'clauses':clauses}
        try:
            response=java_analysis(request,output)
            for item in response['checks']:
                for name in ('symbols','purity'):checks.append(Check(item['id'],name,Status(item[name]),'; '.join(item['issues'])))
        except Exception as exc:
            for c in behavior.clauses:checks.append(Check(c.id,'symbols',Status.UNKNOWN,str(exc)))
        for c in behavior.clauses:
            if c.kind=='assignable':
                checks.extend([Check(c.id,'symbols',Status.PASS),Check(c.id,'purity',Status.NOT_APPLICABLE)])
        tests=[t for t in bundle.expectations if t.method==behavior.method]
        for c in behavior.clauses:
            if skip_expectations:
                checks.append(Check(c.id,'test_expectation',Status.NOT_APPLICABLE,'Explicit ablation'))
                continue
            if not tests:
                checks.append(Check(c.id,'test_expectation',Status.NOT_APPLICABLE,'No direct recoverable test expectation for this method'))
                continue
            status=Status.PASS;reasons=[]
            for test in tests:
                if test.status!='RESOLVED':status=Status.UNKNOWN;reasons.append('Test state unavailable: '+test.id);continue
                normal=test.expected_exception is None
                bindings={**test.inputs,**test.state}
                if normal:bindings[r'\result']=test.expected
                old={**test.inputs,**test.old_state}
                try:
                    requires=[x for x in behavior.clauses if x.kind=='requires']
                    applicable=all(evaluate(parsed[x.id],{**test.inputs,**test.old_state},None,0) for x in requires)
                    if not applicable:
                        # A condition can select one case; coverage is checked collectively below.
                        continue
                    outcome=outcome_status(behavior,test,index)
                    if outcome != Status.PASS:
                        status=outcome;reasons.append('Contract outcome excludes or cannot resolve test outcome: '+test.id);break
                    if c.kind=='signals':
                        if normal:continue
                        match=exception_matches(test.expected_exception,c.exception_type,index)
                        if match is None:raise UnknownValue('Exception hierarchy unavailable: '+test.expected_exception)
                        if not match:continue
                    if c.kind=='ensures' and not normal:continue
                    if c.kind in ('ensures','signals') and not evaluate(parsed[c.id],bindings,old,test.tolerance):
                        status=Status.FAIL;reasons.append('Contradicts expected result: '+test.id);break
                except Exception as exc:
                    if status!=Status.FAIL:status=Status.UNKNOWN
                    reasons.append(str(exc))
            checks.append(Check(c.id,'test_expectation',status,'; '.join(reasons)))
    # Each resolved test must enter at least one behavior of the appropriate kind.
    for test in bundle.expectations:
        if skip_expectations:break
        if test.status!='RESOLVED':continue
        applicable=False;unknown=False
        for b in spec.behaviors:
            if b.method!=test.method:continue
            try:
                if all(evaluate(parsed[c.id],{**test.inputs,**test.old_state}) for c in b.clauses if c.kind=='requires'):
                    outcome=outcome_status(b,test,index)
                    if outcome==Status.PASS:applicable=True
                    elif outcome==Status.UNKNOWN:unknown=True
            except Exception:unknown=True
        checks.append(Check('bundle','test_input_coverage',Status.PASS if applicable else (Status.UNKNOWN if unknown else Status.FAIL),'Test '+test.id))
    if skip_review:
        for c in all_clauses:checks.append(Check(c.id,'evidence_review',Status.NOT_APPLICABLE,'Explicit ablation'))
    elif reviewer is None:
        for c in all_clauses:checks.append(Check(c.id,'evidence_review',Status.UNKNOWN,'Independent evidence reviewer unavailable'))
    else:
        try:
            review=reviewer(spec,bundle,dependency)
            by_id={x['clause_id']:x for x in review.get('checks',[])}
            for c in all_clauses:
                item=by_id.get(c.id,{})
                checks.append(Check(c.id,'evidence_review',Status(item.get('status','UNKNOWN')),item.get('reason','' if item else 'No judgment for clause')))
        except Exception as exc:
            for c in all_clauses:checks.append(Check(c.id,'evidence_review',Status.UNKNOWN,str(exc)))
    runtime_ran=False
    if skip_runtime:
        checks.append(Check('bundle','runtime_check',Status.NOT_APPLICABLE,'Explicit ablation'))
    elif runner is None:
        checks.append(Check('bundle','runtime_check',Status.UNKNOWN,'No project test runner configured'))
    elif not all(c.status==Status.PASS or (c.check=='jml_syntax_types' and c.reason.startswith('OPENJML_TOOL_LIMITATION')) for c in checks if c.check in ('subset_syntax','jml_syntax_types','symbols')):
        checks.append(Check('bundle','runtime_check',Status.UNKNOWN,'Skipped until syntax, OpenJML and symbol checks pass'))
    else:
        from .runtime import runtime_check,old_type_resolver
        resolve=old_type_resolver(bundle)
        runtime=runtime_check(spec,bundle,index,runner,output/'runtime',lambda m,ex:resolve(m,ex,output/'runtime-types'))
        checks.extend(runtime)
        # A verdict exists only if the instrumented tests actually ran.
        runtime_ran=any(c.check=='runtime_bug_detection' for c in runtime)
    covered={c.requirement_id for c in all_clauses if c.kind in ('ensures','signals')}
    uncovered=sorted(set(spec.required_requirements)-covered)
    if uncovered:checks.append(Check('bundle','requirement_coverage',Status.FAIL,'Requirements lack postconditions: '+','.join(uncovered)))
    # A syntactically empty/trivial postcondition must not count as useful coverage.
    for c in all_clauses:
        if c.kind=='ensures' and c.expression.strip()=='true':checks.append(Check(c.id,'concreteness',Status.FAIL,'Trivial postcondition'))
    accepted=acceptance(checks,runtime_ran)
    return ValidationReport(checks,accepted,uncovered)
