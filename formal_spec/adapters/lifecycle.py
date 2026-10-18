"""Explicit JUnit 3/4 setup harnesses for static call-graph entrypoints."""
from pathlib import Path
import re
import uuid

from ..process import run_process
from ..source import walk


def test_harness(index,owner,test,classpath,output,env):
    class_node=index.classes.get(owner)
    source_method=next((m for m in index.methods.values() if m.owner==owner),None)
    if class_node is None or source_method is None:raise ValueError('Test class source is unavailable')
    data=source_method.data
    text=lambda n:data[n.start_byte:n.end_byte].decode() if n else ''
    header=text(class_node).split('{',1)[0]
    # A final test class cannot be subclassed; drive the instance from a
    # same-package harness, which can still call protected setUp/@Before.
    final=bool(re.search(r'\bfinal\b',header))
    class_source=text(class_node)
    # MockitoJUnitRunner's only per-test lifecycle effect before the test body is
    # MockitoAnnotations.initMocks(this); model exactly that and nothing else.
    mockito_runner=bool(re.search(r'@RunWith\(\s*(?:org\.mockito\.runners\.)?MockitoJUnitRunner\.class\s*\)',class_source))
    if mockito_runner:class_source=re.sub(r'@RunWith\(\s*(?:org\.mockito\.runners\.)?MockitoJUnitRunner\.class\s*\)','',class_source)
    if re.search(r'@(?:Rule|ClassRule|RunWith|Parameterized)\b',class_source):raise ValueError('Custom JUnit runners and rules are unsupported')
    constructors=[n for n in class_node.child_by_field_name('body').named_children if n.type=='constructor_declaration']
    parameter_sets=[list(n.child_by_field_name('parameters').named_children) for n in constructors]
    super_args=''
    if constructors and not any(not p for p in parameter_sets):
        if any(len(p)==1 and text(p[0].child_by_field_name('type'))=='String' for p in parameter_sets):super_args='"'+test.name+'"'
        else:raise ValueError('Test constructor cannot be reproduced')
    package=owner.rsplit('.',1)[0] if '.' in owner else ''
    name='BriefHarness_'+uuid.uuid4().hex[:12]
    directory=output/'static-harness';directory.mkdir(parents=True,exist_ok=False)
    lifecycle=['org.mockito.MockitoAnnotations.initMocks(h);'] if mockito_runner else []
    setup=index.lookup_method(owner,'setUp')
    if setup:lifecycle.append('h.setUp();')
    chain=[];current=owner
    while current and current not in chain:chain.append(current);current=index.parents.get(current,'')
    for parent in reversed(chain):
        for method in index.methods.values():
            if method.owner!=parent or method.name=='setUp':continue
            prefix=method.source.split('{',1)[0]
            if re.search(r'@(?:org\.junit\.)?BeforeClass\b',prefix):lifecycle.insert(0,parent+'.'+method.name+'();')
            elif re.search(r'@(?:org\.junit\.)?Before\b',prefix):lifecycle.append('h.'+method.name+'();')
    source=directory/(name+'.java')
    header_line='package '+package+';\n' if package else ''
    if final:
        source.write_text(header_line+'public class '+name+' {\n public static void __brief_entry() throws Throwable { '+owner+' h=new '+owner+'('+super_args+'); '+' '.join(lifecycle)+' h.'+test.name+'(); }\n}\n')
    else:
        source.write_text(header_line+'public class '+name+' extends '+owner+' {\n public '+name+'(){super('+super_args+');}\n public static void __brief_entry() throws Throwable { '+name+' h=new '+name+'(); '+' '.join(lifecycle)+' h.'+test.name+'(); }\n}\n')
    javac=str(Path(env['JAVA_HOME'])/'bin/javac') if env.get('JAVA_HOME') else 'javac'
    compiled=run_process([javac,'-g','-classpath',__import__('os').pathsep.join(classpath),'-d',str(directory),str(source)],cwd=directory,env=env,timeout=60)
    (directory/'compile.txt').write_text(compiled.stdout+compiled.stderr)
    if compiled.returncode:raise ValueError('Static test harness compilation failed: '+compiled.stderr[-2000:])
    return str(directory),((package+'.') if package else '')+name+'.__brief_entry()V'
