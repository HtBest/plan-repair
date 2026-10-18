from __future__ import annotations

from .models import FormalSpecBundle, DependencySlice, to_dict
from .validation.expressions import parse
from lark import Tree,Token


def expression_words(tree):
    """Deterministic English for the accepted AST; never infer new behavior."""
    if isinstance(tree,Token):return str(tree)
    tag=str(tree.data);c=tree.children
    if tag in ('number','string','identifier'):return str(c[0])
    if tag in ('true','false','null'):return tag
    if tag=='result':return 'the return value'
    if tag=='old':return 'the pre-call value of ('+expression_words(c[0])+')'
    if tag=='this':return 'this object'
    if tag=='char':return 'the character '+str(c[0])
    if tag in ('signed','negation','complement'):
        return {'!':'it is false that ','+':'positive ','-':'negative ','~':'the bitwise complement of '}[str(c[0])]+'('+expression_words(c[1])+')'
    if tag=='ternary':return 'if ('+expression_words(c[0])+') then ('+expression_words(c[1])+') otherwise ('+expression_words(c[2])+')'
    if tag=='equivalence':return '('+expression_words(c[0])+') holds exactly when ('+expression_words(c[2])+') holds'
    if tag=='cast':
        from .validation.checker import java_type
        return '('+expression_words(c[1])+') converted to type '+java_type(c[0])
    if tag=='instanceof':
        from .validation.checker import java_type
        return '('+expression_words(c[0])+') is a non-null instance of '+java_type(c[1])
    if tag=='nonnullelements':return '('+expression_words(c[0])+') is a non-null array whose elements are all non-null'
    if tag=='quantified':
        from .validation.checker import java_type
        quantifier='for every' if str(c[0])=='\\forall' else 'for some'
        return quantifier+' '+java_type(c[1])+' '+str(c[2])+' such that ('+expression_words(c[3])+'), ('+expression_words(c[4])+') holds'
    if tag=='postfix':
        value=expression_words(c[0])
        for part in c[1:]:
            if part.data=='member':value='the '+str(part.children[0])+' member of ('+value+')'
            elif part.data=='index':value='the element at zero-based index ('+expression_words(part.children[0])+') in ('+value+')'
            elif part.data=='call':
                args=part.children[0] if part.children else None
                value='the result of calling ('+value+') with arguments ('+(', '.join(expression_words(a) for a in args.children) if args else '')+')'
        return value
    words={'==':'equals','!=':'does not equal','<':'is less than','>':'is greater than','<=':'is at most','>=':'is at least',
           '+':'plus','-':'minus','*':'multiplied by','/':'divided by (integer division truncates toward zero when both operands are integers)',
           '%':'remainder after division (with the dividend sign for integers)','&&':'and (evaluate the right side only if the left is true)',
           '||':'or (evaluate the right side only if the left is false)','==>':'implies (evaluate the right side only if the left is true)',
           '&':'bitwise-and (for booleans: and, evaluating both sides)','|':'bitwise-or (for booleans: or, evaluating both sides)','^':'exclusive-or',
           '<<':'shifted left by','>>':'arithmetically shifted right by','>>>':'logically shifted right by'}
    value=expression_words(c[0])
    for i in range(1,len(c),2):value='('+value+') '+words[str(c[i])]+' ('+expression_words(c[i+1])+')'
    return value


def natural_behavior(behavior):
    outcomes={'normal_behavior':'normal return','exceptional_behavior':'exceptional termination','behavior':'normal return or a listed exception'}
    lines=['Case '+behavior.id+': '+outcomes[behavior.kind]+'.']
    for c in behavior.clauses:
        if c.kind=='assignable':
            sentence='No pre-existing state may be modified.' if c.expression==r'\nothing' else 'Any state may be modified.'
        else:
            prefix={'requires':'This case applies when ','ensures':'On normal return, ','signals':'On throwing '+str(c.exception_type)+', '}[c.kind]
            sentence=prefix+expression_words(parse(c.expression))+'.'
        lines.append(sentence)
    if behavior.kind=='exceptional_behavior':lines.append('The method must terminate exceptionally; the exception must be of type '+next(c.exception_type for c in behavior.clauses if c.kind=='signals')+' or a subtype.')
    elif behavior.kind=='normal_behavior':lines.append('When this case applies, the method must terminate normally.')
    else:
        types=list(dict.fromkeys(c.exception_type for c in behavior.clauses if c.kind=='signals'))
        lines.append('Normal return is permitted. Any thrown exception must be one of '+', '.join(types)+' or a subtype and satisfy all matching exception clauses.')
    return '\n'.join(lines)


def dependency_context(dependency: DependencySlice,limit=8000):
    lines=['## Relevant dependencies'];used=0;kept=set()
    for node in dependency.nodes:
        line=node['id']+': '+node['method']+' line '+str(node.get('line'))+' '+node.get('code','')
        if used+len(line)>limit:
            lines.append('Remaining dependency nodes omitted by fixed context budget; full graph is saved.');break
        lines.append(line);used+=len(line);kept.add(node['id'])
    omitted_edges=0
    for edge in dependency.edges:
        line=edge['from']+' -> '+edge['to']+' '+','.join(edge.get('kinds',[]))
        if edge['from'] in kept and edge['to'] in kept and used+len(line)<=limit:
            lines.append(line);used+=len(line)
        else:omitted_edges+=1
    if omitted_edges:lines.append(str(omitted_edges)+' dependency edges omitted by context selection; full graph is saved.')
    if dependency.unknowns:lines.append('Unresolved dependencies: '+'; '.join(dependency.unknowns[:10]))
    return '\n'.join(lines)


def jml_behavior(behavior,visibility='') -> str:
    lines = ['/*@ ' + (visibility+' ' if visibility else '') + behavior.kind]
    for clause in behavior.clauses:
        prefix = 'signals (' + str(clause.exception_type) + ' e)' if clause.kind == 'signals' else clause.kind
        lines.append('  @ ' + prefix + ' ' + clause.expression.rstrip(';') + ';')
    if behavior.kind in ('exceptional_behavior','behavior'):
        types=list(dict.fromkeys(c.exception_type for c in behavior.clauses if c.kind=='signals'))
        lines.append('  @ signals_only '+', '.join(types)+';')
    lines.append('  @*/')
    return '\n'.join(lines)


def jml_contract(behaviors,visibility='') -> str:
    """Keep multiple behavior cases in one annotation for a single method."""
    bodies=[jml_behavior(b,visibility).removeprefix('/*@ ').removesuffix('\n  @*/') for b in behaviors]
    return '/*@ '+'\n  @ also\n  @ '.join(bodies)+'\n  @*/'


def render(spec: FormalSpecBundle, dependency: DependencySlice, limit: int = 8000,presentation='jml') -> str:
    if presentation not in ('jml','natural'):raise ValueError('Unknown contract presentation')
    lines = ['## Validated Behavioral Contracts', 'Use these expected behaviors to guide repair. Validation is evidence checking, not a proof of correctness.']
    lines.append('Integer specification arithmetic uses mathematical integers. Typed equality follows Java/JML semantics, including reference identity for reference types. All applicable cases must hold.')
    grouped={}
    for behavior in spec.behaviors:grouped.setdefault(behavior.method,[]).append(behavior)
    for method,behaviors in grouped.items():
        lines += ['### ' + method]
        if presentation=='jml':lines+=['```java',jml_contract(behaviors),'```']
        else:lines += [natural_behavior(b) for b in behaviors]
        for behavior in behaviors:
            for clause in behavior.clauses: lines.append('Evidence ' + clause.id + ': ' + ', '.join(clause.evidence_ids))
    lines.append(dependency_context(dependency,limit))
    return '\n'.join(lines)
