"""Agentic contract writer: the generator iterates with real checking tools.

The writer LLM receives the evidence and dependency context, then works in a
tool loop (OpenAI-compatible function calling). Tools wrap the deterministic
validators and read-only source access; they never call another model, and
the independent evidence review stays outside the loop. `submit_contract`
runs every deterministic check; the loop ends when the writer submits a
contract that passes them, or when the step budget is exhausted. The final
accepted/rejected decision is always made by `checker.validate` with the
independent reviewer, exactly as for non-agentic generation.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .models import FormalSpecBundle, Status, to_dict
from .rendering import dependency_context, jml_contract
from .source import SourceIndex, walk

AGENT_SYSTEM = r'''You write evidence-grounded JML behavior contracts for Java methods, for an
automated program-repair study. The contract states the INTENDED (repaired) behavior.
Documentation and failing-test expectations are the reference; the buggy code is
context, not proof of correct behavior. A correct contract must be violated by the
buggy code in the failing trigger test and must hold in every currently passing test.

Work with the tools until submit_contract reports that every deterministic check
passes, then stop. Typical loop: read sources you need (read_method, read_class,
search_source), draft, check_contract (fast: syntax, OpenJML type check, symbols,
purity, static test expectations), fix, run_tests (instruments the contract into a
copy of the project and runs its tests), fix, review_contract, fix, submit_contract.

Contract format (JSON object passed to the tools):
{"schema_version":"1.0","required_requirements":["r1",...],"explanation":"...",
 "behaviors":[{"id":"b1","method":"<exact supplied signature>","kind":"normal_behavior",
   "clauses":[{"id":"c1","kind":"requires|ensures|signals|assignable","expression":"...",
               "exception_type":null,"evidence_ids":["<supplied evidence id>"],"requirement_id":"r1"}]}]}
Behavior kinds: normal_behavior (must return; needs ensures), exceptional_behavior (must
throw; exactly one signals), behavior (may return or throw; ensures plus signals; the
listed exception types are the only ones allowed). Every behavior needs at least one
clause; every required requirement needs an ensures or signals clause; every clause needs
supplied evidence IDs and a declared requirement_id. Clause/behavior IDs are unique.

Expression language (Java expression syntax plus JML): literals, names in scope at
method entry (parameters, fields, this), \result, \old(e), field/array access, calls to
side-effect-free methods (library methods OpenJML declares pure, and project methods
whose bodies do not write state), ! && || ==> <==> ?: == != < <= > >= + - * / %
& | ^ ~ << >> >>>, casts, instanceof, \nonnullelements(a), and bounded quantifiers
(\forall int i; lo <= i && i < hi; P) / (\exists ...). Arithmetic is mathematical in
OpenJML but Java at runtime; avoid relying on overflow. A clause must be defined
whenever it is evaluated: guard dereferences (x != null && x.f()), indexes and
divisions. A public method's contract may name private fields.

What makes a contract useful (an independent reviewer judges this after submission):
* State the repaired OUTCOME, not only the absence of the observed failure. For the
  failing scenario, say what the method must return or which state it must produce
  (e.g. the parsed value, the returned element, the updated field), generalized to the
  class of inputs the documentation covers. "Does not throw X" or "result != null"
  alone does not capture a wrong-result bug.
* Conditions must describe the input class precisely. A loose regex or string test that
  also admits malformed inputs is an unsupported restriction.
* Use exception clauses only for documented exceptional cases.
* Cover every supplied target method; each one needs a behavior for its part of the
  failing scenario.
Proven patterns (reviewers reject the weak forms on the left):
* Wrong value -> state the value. Not "\result != null" but e.g. for bounds over data:
  ensures \result != null ==> (\forall int s; 0 <= s && s < d.getSeriesCount();
    (\forall int i; 0 <= i && i < d.getItemCount(s); !Double.isNaN(d.getXValue(s, i))
      ==> \result.getLowerBound() <= d.getXValue(s, i)))
  plus the matching "attained" clause with \exists. Nested bounded quantifiers are fine.
* Must succeed -> normal_behavior with a precise requires for the documented valid
  input class, so the method is REQUIRED to return (a `behavior` with signals clauses
  only PERMITS exceptions and does not force success).
* Must throw -> exceptional_behavior with a precise requires and exactly one signals
  of the documented type; do not hang requirements on message text.
* Applicability conditions describe the input generally (the data the documentation
  talks about: non-empty, contains a usable value, ...), never a concrete class or a
  count that merely happens to hold in the test.
* Reference behavior = documentation plus the failing test's expected values: when the
  test asserts a concrete result, write the general rule that yields it, then confirm
  with run_tests that the buggy code violates it in the failing test.
* State every observable effect the documentation names for the repaired scenario:
  the returned value AND documented state changes (e.g. a ParsePosition index advanced
  to where parsing stopped, a parser's current token/text after advancing, a cached
  field recomputed). Relate results to the inputs, not to constants from the test.
* \old(...) must not mention a quantified variable; capture the whole collection or
  array instead (e.g. \old(list.size())) or quantify over post-state values only.
* Scope check before submitting - the reviewer rejects both directions:
  - Over-general: a postcondition must hold for EVERY input its requires admits. If you
    state a value derived from item 0 / the first record, the requires must make that
    the whole input (e.g. exactly one item), or the ensures must aggregate over all
    items with quantifiers.
  - Over-narrow: do not condition on exact implementation classes (getClass() == X),
    one test's constants, or one representation, when the documentation describes a
    general input class; state the rule over the documented input class.
  - Exceptions: an exceptional behavior lists the exact documented type for its case;
    if other documented exceptions (e.g. IOException while reading) can occur under the
    same requires, use kind behavior listing all of them, or narrow the requires.
  - Cover every input path the failing test uses (e.g. headers given explicitly AND
    read from the first record).
* The reviewer sees the evidence bundle plus every source you opened with read_method
  or read_class. Cite the evidence IDs that support each clause; do not rely on facts
  from sources you have not opened.
Use review_contract to get the reviewer's opinion before submitting; address every
FAIL reason and every missing requirement it lists.

If check_contract reports purity UNKNOWN for a library call, that method has no
purity guarantee: do not keep retrying it. Use pure_methods to find an alternative
(e.g. size()/get(i) instead of toArray(T[]), a field or getter instead of a stream
method), or express the requirement through other pure observers.

Sources you open with read_method/read_class become evidence with the ID printed at
the top of the result ("read-source:..." / "read-class:..."); cite those IDs for
clauses that rely on them so the reviewer can verify the facts.

Rules: target only supplied method signatures. Do not invent APIs, model fields or
preconditions. Never add a requires that excludes the failing test's input. Do not
encode test-specific constants as general behavior unless documentation supports it.
Prefer a few precise, general clauses that capture the documented behavior relevant to
the defect over exhaustive restatements of the implementation. Tautologies (ensures
true) do not count. If a behavior truly cannot be expressed, say so in explanation, but
still submit the strongest sound contract you can.
'''

TOOLS = [
    {'type': 'function', 'function': {'name': 'read_method', 'description': 'Source and Javadoc of a project method (production or test). Accepts a full signature, or Class.method to list overloads.',
     'parameters': {'type': 'object', 'properties': {'method': {'type': 'string'}}, 'required': ['method']}}},
    {'type': 'function', 'function': {'name': 'read_class', 'description': 'Field declarations, constructors and method signatures of a project class (bodies omitted).',
     'parameters': {'type': 'object', 'properties': {'class_name': {'type': 'string', 'description': 'Fully qualified class name'}}, 'required': ['class_name']}}},
    {'type': 'function', 'function': {'name': 'search_source', 'description': 'Regex search over project production and test sources; returns up to 40 matching lines with file:line.',
     'parameters': {'type': 'object', 'properties': {'pattern': {'type': 'string'}}, 'required': ['pattern']}}},
    {'type': 'function', 'function': {'name': 'pure_methods', 'description': 'Library methods of a JDK class (and its supertypes) that OpenJML declares pure, i.e. callable in contracts. Library methods not listed have no purity guarantee and yield purity UNKNOWN.',
     'parameters': {'type': 'object', 'properties': {'class_name': {'type': 'string', 'description': 'Fully qualified class name, e.g. java.util.Properties'}}, 'required': ['class_name']}}},
    {'type': 'function', 'function': {'name': 'check_contract', 'description': 'Fast checks: schema, expression syntax, OpenJML type check, symbol resolution, purity of called methods, static test expectations. Returns every failing or unknown item.',
     'parameters': {'type': 'object', 'properties': {'contract': {'type': 'object'}}, 'required': ['contract']}}},
    {'type': 'function', 'function': {'name': 'run_tests', 'description': 'Instrument the contract into a copy of the project and run its tests (slow, ~0.5-3 min). Reports clauses violated in passing tests, undefined expressions, and whether the buggy code violates the contract in the failing trigger test.',
     'parameters': {'type': 'object', 'properties': {'contract': {'type': 'object'}}, 'required': ['contract']}}},
    {'type': 'function', 'function': {'name': 'review_contract', 'description': 'Independent evidence review of a contract (the same reviewer that judges the submission). Returns PASS/FAIL/UNKNOWN per clause with reasons, and missing critical requirements. Advisory only.',
     'parameters': {'type': 'object', 'properties': {'contract': {'type': 'object'}}, 'required': ['contract']}}},
    {'type': 'function', 'function': {'name': 'submit_contract', 'description': 'Run all deterministic checks (check_contract + run_tests). If everything passes the contract is submitted for independent review and the session ends; otherwise the problems are returned.',
     'parameters': {'type': 'object', 'properties': {'contract': {'type': 'object'}}, 'required': ['contract']}}},
]

DETERMINISTIC = {'evidence_references', 'subset_syntax', 'jml_syntax_types', 'symbols', 'purity', 'test_expectation',
                 'test_input_coverage', 'requirement_coverage', 'concreteness', 'runtime_check', 'runtime_bug_detection', 'runtime_attribution'}


def _limit(text, size=6000):
    return text if len(text) <= size else text[:size] + '\n... [' + str(len(text) - size) + ' more characters omitted]'


class Toolbox:
    """Read-only sources plus deterministic validation for one defect."""

    def __init__(self, bundle, dependency, runner, output: Path, pure_allowlist=None, skip_expectations=False, skip_dependencies=False, skip_runtime=False, reviewer=None):
        self.bundle = bundle;self.dependency = dependency;self.runner = runner;self.output = output;self.skip_runtime = skip_runtime
        # reviewer(spec) -> review dict; None disables the advisory review tool.
        self.reviewer = reviewer
        self.index = SourceIndex(bundle.source_roots);self.calls = 0
        self.pure_allowlist = pure_allowlist or [];self.skip_expectations = skip_expectations;self.skip_dependencies = skip_dependencies

    def _cite(self, evidence_id, kind, text, file='', line=None):
        """Add verbatim project source the writer read to the evidence bundle,
        so the independent reviewer sees the same facts and can check them."""
        from .models import Evidence
        if not any(e.id == evidence_id for e in self.bundle.evidence):
            self.bundle.evidence.append(Evidence(evidence_id, kind, text, file, line))
        return evidence_id

    def read_method(self, method):
        if method in self.index.methods:
            m = self.index.methods[method]
            cited = self._cite('read-source:' + m.signature, 'read_source', (m.javadoc + '\n' if m.javadoc else '') + m.source, m.file, m.start)
            return _limit('// evidence id: ' + cited + '\n' + (m.javadoc + '\n' if m.javadoc else '') + m.source + '\n// ' + m.file + ':' + str(m.start))
        owner, _, name = method.rpartition('.')
        name = name.split('(')[0]
        matches = [m for m in self.index.methods.values() if m.name == name and (m.owner == owner or m.owner.endswith('.' + owner) or not owner)]
        if len(matches) == 1:return self.read_method(matches[0].signature)
        if matches:return 'Overloads: ' + '; '.join(sorted(m.signature for m in matches)[:30])
        return 'No project method matches ' + method

    def read_class(self, class_name):
        node = self.index.classes.get(class_name)
        if node is None:
            candidates = [c for c in self.index.classes if c.endswith('.' + class_name)]
            if len(candidates) == 1:return self.read_class(candidates[0])
            return 'Unknown project class ' + class_name + ('; candidates: ' + ', '.join(candidates[:10]) if candidates else '')
        data = self.index.class_data[class_name]
        text = lambda n: data[n.start_byte:n.end_byte].decode(errors='replace')
        lines = []
        header = text(node).split('{', 1)[0].strip()
        lines.append(header + ' {')
        for child in node.child_by_field_name('body').named_children:
            if child.type in ('field_declaration', 'enum_constant'):lines.append('  ' + ' '.join(text(child).split()))
            elif child.type in ('method_declaration', 'constructor_declaration'):
                body = child.child_by_field_name('body')
                lines.append('  ' + ' '.join(data[child.start_byte:body.start_byte if body else child.end_byte].decode(errors='replace').split()) + (' { ... }' if body else ''))
            elif child.type in ('class_declaration', 'interface_declaration', 'enum_declaration'):
                lines.append('  ' + ' '.join(text(child).split('{', 1)[0].split()) + ' { ... }')
        superclass = self.index.parents.get(class_name)
        outline = '\n'.join(lines + ['}'] + (['// superclass: ' + superclass] if superclass else []))
        cited = self._cite('read-class:' + class_name, 'read_source', outline)
        return _limit('// evidence id: ' + cited + '\n' + outline)

    def search_source(self, pattern):
        try:regex = re.compile(pattern)
        except re.error as exc:return 'Invalid regex: ' + str(exc)
        found = []
        for root in self.bundle.source_roots:
            for path in sorted(Path(root).rglob('*.java')):
                for number, line in enumerate(path.read_text(errors='replace').splitlines(), 1):
                    if regex.search(line):
                        found.append(str(path.relative_to(root)) + ':' + str(number) + ': ' + line.strip()[:200])
                        if len(found) >= 40:return '\n'.join(found) + '\n... (truncated at 40 matches)'
        return '\n'.join(found) or 'No matches'

    def pure_methods(self, class_name):
        from .validation.checker import JML_PURE_METHODS
        import importlib
        names = {class_name}
        # Supertypes through the JDK class files are not indexed; include the
        # common collection/stream/number interfaces a class may inherit from.
        families = {'java.util.Properties': ['java.util.Hashtable', 'java.util.Map', 'java.util.Dictionary'],
                    'java.util.ArrayList': ['java.util.List', 'java.util.Collection', 'java.util.AbstractList', 'java.util.AbstractCollection'],
                    'java.util.LinkedList': ['java.util.List', 'java.util.Collection', 'java.util.Deque'],
                    'java.util.HashMap': ['java.util.Map', 'java.util.AbstractMap'], 'java.util.TreeMap': ['java.util.Map', 'java.util.SortedMap'],
                    'java.util.LinkedHashMap': ['java.util.HashMap', 'java.util.Map'], 'java.util.HashSet': ['java.util.Set', 'java.util.Collection'],
                    'java.util.List': ['java.util.Collection'], 'java.util.Set': ['java.util.Collection'], 'java.lang.StringBuilder': ['java.lang.CharSequence'],
                    'java.lang.String': ['java.lang.CharSequence', 'java.lang.Object']}
        names.update(families.get(class_name, []));names.add('java.lang.Object')
        found = sorted(m for m in JML_PURE_METHODS if m and m.rsplit('(', 1)[0].rsplit('.', 1)[0] in names)
        if not found:return 'OpenJML declares no pure methods for ' + class_name + ' (or it is not a JDK class; project methods are checked from their bodies).'
        return _limit('\n'.join(found), 6000)

    def _spec(self, contract):
        if isinstance(contract, str):
            try:contract = json.loads(contract)
            except json.JSONDecodeError as exc:raise ValueError('contract is not valid JSON (pass it as a JSON object, not a string): ' + str(exc))
        return FormalSpecBundle.from_dict(contract)

    def _validate(self, contract, runtime):
        from .validation.checker import validate
        try:spec = self._spec(contract)
        except Exception as exc:
            hint = ''
            if re.search(r'[\]\[{}]', str(exc)):
                hint = (' A field value contains JSON brackets: the contract object was garbled while being written. '
                        'Rebuild the whole contract object from scratch and check every requirement_id is exactly one of required_requirements.')
            return None, 'Schema error: ' + str(exc) + hint
        self.calls += 1
        report = validate(spec, self.bundle, self.dependency, self.output / ('tool-' + str(self.calls)), reviewer=None, pure_allowlist=self.pure_allowlist,
                          skip_review=True, skip_expectations=self.skip_expectations, skip_dependencies=self.skip_dependencies,
                          runner=self.runner if runtime else None, skip_runtime=self.skip_runtime or not runtime)
        return spec, report

    @staticmethod
    def _problems(report, runtime):
        """Blocking items under exactly the final acceptance rule.

        Items the final validator tolerates (evidence limitations superseded by
        a runtime verdict, OpenJML tool limitations with symbols PASS) are
        reported as notes, never as blockers, so the writer is not stuck on
        problems it cannot fix and nothing blocks that would later be accepted.
        """
        from .validation.checker import acceptance
        runtime_ran = runtime and any(c.check == 'runtime_bug_detection' for c in report.checks)
        relevant = [c for c in report.checks if c.check in DETERMINISTIC | {'dependency_semantics', 'test_mapping'}]
        lines, notes = [], []
        for c in relevant:
            if c.status not in (Status.FAIL, Status.UNKNOWN):continue
            line = c.status.value + ' ' + c.check + ' [' + c.clause_id + ']: ' + _limit(c.reason, 1500)
            if c.status == Status.UNKNOWN and acceptance([c] + [x for x in report.checks if x.check == 'symbols'], runtime_ran or not runtime):
                notes.append('tolerated limitation, no action needed: ' + line[:300])
            elif not runtime and c.status == Status.UNKNOWN and (c.check in ('dependency_semantics', 'test_mapping') or c.reason.startswith(('Test state unavailable', 'OPENJML_TOOL_LIMITATION'))):
                notes.append('limitation; tolerated once run_tests produces a verdict: ' + line[:300])
            else:lines.append(line)
        notes += [c.check + ': ' + c.reason[:300] for c in report.checks if c.check == 'runtime_bug_detection' and c.status == Status.PASS]
        return lines, notes

    def check_contract(self, contract):
        spec, report = self._validate(contract, runtime=False)
        if spec is None:return report
        problems, notes = self._problems(report, False)
        jml = jml_contract(spec.behaviors) if spec.behaviors else ''
        return (('All fast checks pass.' if not problems else 'Problems:\n' + '\n'.join(problems)) + ('\nNotes:\n' + '\n'.join(notes) if notes else '')
                + '\nRendered JML:\n' + jml)

    def run_tests(self, contract):
        spec, report = self._validate(contract, runtime=True)
        if spec is None:return report
        problems, notes = self._problems(report, True)
        return ('All checks pass, including the project tests.' if not problems else 'Problems:\n' + '\n'.join(problems)) + ('\n' + '\n'.join(notes) if notes else '')

    def review_contract(self, contract):
        if self.reviewer is None:return 'Review is not available in this configuration.'
        try:spec = self._spec(contract)
        except Exception as exc:return 'Schema error: ' + str(exc)
        data = self.reviewer(spec)
        lines = [c.get('status', 'UNKNOWN') + ' [' + str(c.get('clause_id')) + ']: ' + str(c.get('reason', '')) for c in data.get('checks', []) if not str(c.get('reason', '')).startswith('Missing critical requirements:')]
        missing = data.get('missing_requirements') or []
        if data.get('note'):return data['note']
        return '\n'.join(lines + (['MISSING REQUIREMENTS: ' + json.dumps(missing, ensure_ascii=False)] if missing else ['No missing requirements reported.']))

    def submit(self, contract):
        spec, report = self._validate(contract, runtime=True)
        if spec is None:return None, report
        from .validation.checker import acceptance
        problems, notes = self._problems(report, True)
        if problems:return None, 'Not submitted. Fix these problems first:\n' + '\n'.join(problems)
        # Same rule as the final validator, minus the independent review.
        deterministic = [c for c in report.checks if c.check != 'evidence_review']
        runtime_ran = any(c.check == 'runtime_bug_detection' for c in report.checks)
        if not acceptance(deterministic, runtime_ran):
            return None, 'Not submitted: deterministic checks are not accepted; rerun run_tests and fix any FAIL.'
        return spec, 'Submitted.'


class AgentWriter:
    """Tool-calling generation loop; returns the submitted (or last) contract."""

    def __init__(self, client, max_steps=40, max_tool_output=8000):
        self.client = client;self.max_steps = max_steps;self.max_tool_output = max_tool_output

    def run(self, bundle, dependency, toolbox: Toolbox, feedback='', record=None):
        from .generation import input_prompt
        messages = [{'role': 'system', 'content': AGENT_SYSTEM},
                    {'role': 'user', 'content': input_prompt(bundle, dependency, feedback)}]
        transcript = [];usage = [];last_contract = None;submitted = None;started = time.monotonic()
        for step in range(1, self.max_steps + 1):
            reply = self.client.chat(messages, TOOLS)
            usage.append({'step': step, 'input_tokens': reply.input_tokens, 'output_tokens': reply.output_tokens, 'model': reply.model})
            message = {'role': 'assistant', 'content': reply.content or ''}
            if reply.tool_calls:message['tool_calls'] = reply.tool_calls
            messages.append(message)
            if not reply.tool_calls:
                transcript.append({'step': step, 'assistant': reply.content})
                messages.append({'role': 'user', 'content': 'Use the tools: call submit_contract with your contract once check_contract and run_tests pass. Do not answer in plain text.'})
                continue
            for call in reply.tool_calls:
                name = call['function']['name']
                try:arguments = json.loads(call['function'].get('arguments') or '{}')
                except json.JSONDecodeError as exc:arguments = None;result = 'Arguments are not valid JSON: ' + str(exc)
                if arguments is not None:
                    try:
                        if name == 'submit_contract':
                            last_contract = arguments.get('contract')
                            spec, result = toolbox.submit(last_contract)
                            if spec is not None:submitted = spec
                        elif name in ('check_contract', 'run_tests', 'review_contract'):
                            last_contract = arguments.get('contract')
                            result = getattr(toolbox, name)(last_contract)
                        elif name in ('read_method', 'read_class', 'search_source', 'pure_methods'):
                            result = getattr(toolbox, name)(**arguments)
                        else:result = 'Unknown tool ' + name
                    except Exception as exc:
                        result = 'Tool error: ' + type(exc).__name__ + ': ' + str(exc)[:1500]
                result = _limit(str(result), self.max_tool_output)
                transcript.append({'step': step, 'tool': name, 'arguments': arguments, 'result': result})
                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': result})
            if record:record(transcript, usage)
            if submitted is not None:break
        return {'spec': submitted, 'last_contract': last_contract, 'transcript': transcript, 'usage': usage,
                'steps': len(usage), 'submitted': submitted is not None, 'elapsed_seconds': time.monotonic() - started}
