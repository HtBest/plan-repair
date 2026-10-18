from __future__ import annotations

import json

from .llm import parse_json
from .models import FormalSpecBundle, to_dict
from .rendering import dependency_context

GENERATION_SYSTEM = r'''Generate evidence-grounded Java behavior contracts in the supported JML subset.
Use documentation and test EXPECTATIONS as intended behavior; buggy code is context,
not proof of correct behavior. Dependency edges explain value and condition origins.
Only target supplied method signatures. Never invent APIs or preconditions. Do not
exclude the failing test input. Preserve normal/exceptional cases as whole behaviors.
Expressions: scalar boolean/numeric/null relations, arrays, \result, \old(expression),
and resolvable pure method calls. No quantifiers, model variables or loop invariants.
Frame clauses support only \nothing and \everything, and require direct evidence.
Do not generate vague or tautological postconditions. Explain unsupported requirements.
Return JSON only, schema:
{"schema_version":"1.0","required_requirements":["r1"],"explanation":"...",
 "behaviors":[{"id":"b1","method":"fully.qualified.method(int)",
 "kind":"normal_behavior","clauses":[
 {"id":"c1","kind":"ensures","expression":"\\result == x + 1",
  "evidence_ids":["provided-id"],"requirement_id":"r1"}]}]}
Allowed clause kinds: requires, ensures, signals, assignable.
signals needs exception_type. Behavior kind: normal_behavior, exceptional_behavior or
behavior. Use kind behavior for a method that may return normally or throw: provide
ensures and one or more signals with explicit exception_type. This restricts allowed
exceptions to those types (and subtypes) without requiring an I/O failure to occur.
Each normal case needs ensures; each exceptional case needs exactly one signals type.
For exceptional cases the renderer also emits signals_only with that explicit type.
List all critical requirements explicitly. Each clause needs source evidence IDs.
'''

REVIEW_SYSTEM = '''Independently assess every formal clause against original evidence.
Buggy implementation is not the reference answer. A failure-source or stack-trace
evidence item records behavior that must be repaired; do not reject a desired clause
merely because the buggy source currently violates it. Check documented intent,
failing-test expectations, dependencies, variable scope, applicability of preconditions,
and coverage of critical behavior. Reject invented APIs, unsupported restrictions,
vacuous contracts, test-specific hardcoding and contradictions with intended behavior.
A test passing a contract is not enough to establish general support. If evidence is
insufficient return UNKNOWN. A clause that rules out the demonstrated bug is acceptable
when supported by documentation or a failing-test expectation; state that it is a
repair obligation rather than an observation of the buggy implementation.
Return JSON {"checks":[{"clause_id":"...","status":"PASS|FAIL|UNKNOWN",
"reason":"specific evidence-grounded reason"}],"missing_requirements":[]}.
'''


def input_prompt(bundle,dependency,feedback: str='') -> str:
    return json.dumps({'evidence':to_dict(bundle),'dependencies':dependency_context(dependency),'dependency_status':dependency.status,'dependency_configuration':dependency.configuration,'feedback':feedback},ensure_ascii=False,indent=2)


def generate(client,bundle,dependency,feedback='',on_response=None):
    prompt=input_prompt(bundle,dependency,feedback)
    response=client.complete(GENERATION_SYSTEM,prompt)
    if on_response:on_response(response,prompt)
    return FormalSpecBundle.from_dict(parse_json(response.content)),response,prompt


def review(client,spec,bundle,dependency,on_response=None):
    prompt=json.dumps({'contract':to_dict(spec),'evidence':to_dict(bundle),'dependencies':dependency_context(dependency),'dependency_status':dependency.status},ensure_ascii=False)
    response=client.complete(REVIEW_SYSTEM,prompt)
    if on_response:on_response(response,prompt)
    data=parse_json(response.content)
    if data.get('missing_requirements'):
        for b in spec.behaviors:
            for c in b.clauses:data.setdefault('checks',[]).append({'clause_id':c.id,'status':'FAIL','reason':'Missing critical requirements: '+str(data['missing_requirements'])})
    return data,response,prompt
