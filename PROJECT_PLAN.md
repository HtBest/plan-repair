# Specification-Guided Repair — Implementation Plan

**Scope.** Generate and validate specifications, then supply them to existing
repair backends (RepairAgent, ReInFix) as prompt context only. Do not
instrument the program or execute the generated specs during repair, and add
no spec-violation feedback. Keep each backend's existing patch validation.
Generation, checking and filtering produce evidence-checked context, not a
proof of correctness.

## Step 1 — Identify relevant methods

- Start from the failing assertion or exception location. It is a starting
  point, not the assumed bug location.
- Analyze callers, callees and data/control dependencies. Select methods that
  produce, transform or consume relevant values, or update relevant shared
  state.
- Configurable analysis-depth and method-count limits.
- Prioritize with failing-test coverage: split executed and unexecuted
  methods, rank each group by dependency distance from the failure location,
  and reserve part of the context budget for statically related, unexecuted
  methods.
- Record why each selected method was included.

Output: selected methods and their dependency relationships.

Runtime call edges: some calls are made by the JVM or a framework rather
than written in the code, so a static call graph cannot see them.
Examples are reflection, serialization callbacks such as `readResolve`,
and generated proxies such as CGLIB/Mockito. A Java agent (`java-agent/`,
Java 8 bytecode; build with `mvn -f java-agent/pom.xml package`) runs next to
JaCoCo while the failing test runs:

- Every method of a project class reports its entry. For its first 20 calls,
  the agent walks the stack to the nearest calling project method and
  records which non-project frame, if any, lies in between.
- Kept: calls with such a frame in between (reflection, serialization,
  proxies), and calls into executed methods missing from the static call
  graph. Direct calls between project methods are already static edges.
- The kept calls extend the neighbourhood in both directions, from the
  failure location, the failing stack and the methods already reached. Each
  runtime edge costs `runtime_edge_cost` (2, versus 1 for a static edge),
  within `max_depth`.
- Selected methods record the reason ("runtime call ... through X"), and
  `relationships` mark such calls as `observed: runtime`.

`SPECREPAIR_RUNTIME_CALLS=0` turns the recorder off. Without the jar, Step 1
runs as before and records `NO_RECORDER_JAR`.

## Step 2 — Collect generation inputs

For each selected method collect: signature, implementation, fields and
related interfaces; relevant callers, callees and dependency relationships;
documentation, relevant tests and assertions, failure information; existing
context and analysis artifacts from the previous system.

Assign evidence IDs and keep source locations. IDs only link generated
clauses, assessment results and source evidence; they do not establish
correctness. Buggy implementations are structural context, not authoritative
descriptions of correct behavior.

Output: one structured context file per bug.

Fields of the previous system: Step 2 collects the same kinds of context the
informal-plan generator used, per selected method:

- Javadoc, the method body, the class header with fields, the failing test
  source and the failure output.
- Other overloads of the method ("sibling methods") and short methods of the
  same class with the same return and parameter types ("peer methods", e.g.
  `subtract` for `add(Complex)`), at most 3 of each.

Its ground-truth fields are not collected (buggy-lines, the code window
around them, extra buggy locations, localization info). `context.json`
records this mapping under `previous_system`. The informal plan itself is
not an input.

## Step 3 — Generate candidate specifications

Format: the four-field specification of Zhang, Wang and Zhai, *Breaking the
Myth: Can Small Models Infer Postconditions Too?* (arXiv:2507.10182) — `import`,
`pre-ghost`, `post-ghost`, `condition` — extended with `requires`,
`internal-conditions` and, only when documented, `signals` (see
"Specification format"). Every selected method gets a generation attempt;
an explicit `insufficient_evidence` with a reason is an allowed outcome. Generate directly
from the collected inputs, not by translating an informal plan. Each clause
gets an ID; clause-to-evidence links are stored separately from the spec. Do
not generalize a test-specific expectation without supporting evidence.

Output: candidate specs and clause-to-evidence mappings.

## Step 4 — Check and filter specifications

In order:

1. Deterministic checks: format; parse Java fragments in the right context
   (method entry for `requires`/`pre-ghost`, method exit for `post-ghost`/
   `condition`, the anchored statement for internal conditions); variable
   scope, resolvable symbols and types; obvious tautologies or contradictions.
   Return unknown when missing context prevents a decision.
2. LLM assessment with the specs and source evidence. Per clause: evidence
   support, intended (not buggy) behavior, pre/post-state usage, logical
   consistency, unsupported implementation requirements, and the null-check
   distinction below. Verdict supported / contradicted / insufficient
   evidence, with a short explanation and evidence references.
3. Final checks: rerun deterministic checks on any revised clause. Keep
   supported clauses that pass the required checks; record rejected and
   unresolved clauses.

Output: filtered specs and an assessment log.

Implementation (`specrepair/check.py`, `specrepair/assess.py`;
`python -m specrepair.assess STEPS12_DIR STEP3_DIR BUG... --output OUT [--rounds N]`):

- Generation-check rounds, as in the previous system's spec verifier
  (`--rounds`, default `SPECREPAIR_ROUNDS=3`; 1 = filter Step 3's specs
  only). After round 1, methods with rejected clauses (failed checks or
  contradicted) are regenerated: the Step 3 prompt plus the kept clauses,
  the declared ghosts, and each rejected clause with its reason, the
  assessor's explanation and the aspects with problems. Insufficient
  evidence is not retried. The new clauses are merged after the kept ones
  (a redeclared ghost or a second condition is dropped), everything is
  checked again, and only the new clauses are assessed; the kept ones are
  locked with their earlier verdicts. A round is accepted for a method only
  if every locked clause is still kept and at least one clause is added;
  otherwise the method stops. The feedback comes from Step 4 only: no ground
  truth, no test or repair results. Step 3's output stays the first round,
  and Step 6's `generated_specs` uses it; `filtered_specs` uses the final
  round. Each round is logged in `rounds/round-N.json`, and the summary has
  per-round counts and tokens. The number of rounds is a candidate ablation
  (1 / 2 / 3).

- Deterministic checks per clause: format and evidence links; Java syntax;
  purity (no assignment or increment; calls with mutating names are warnings);
  state (`requires`, `signals.when` and `pre-ghost` must not read `ret` or
  post-ghosts); logic; context. The logic check flags:
  - literal `true`/`false`, `a && !a`, `a || !a` and `x.equals(x)`;
  - comparisons with number literals that no value satisfies together
    (`x > 5 && x < 3`, `x == 1 && x == 2`), within one clause, across
    `requires` clauses, and between an internal condition's `when` and
    `condition`;
  - mutually exclusive `requires`;
  - a `when` that already implies or excludes its internal condition.

  It does not flag `x != x`, which is the NaN test.
- The context check compiles fragments with javac against the bug's compiled
  Defects4J checkout. Nothing runs. Entry clauses and the pre-ghost go into a
  synthetic method that takes the target's parameters, placed next to the
  target. `condition` and the post-ghost go into a second synthetic method
  that also takes `ret`. Internal conditions go into the anchored method,
  before or after the statement that contains the anchor (before it when that
  statement is a `return`/`throw`), with `binds` as local variables. These
  are declared with `var`; for javac before 10, each bound expression is
  first assigned to `java.lang.Void` in a probe compile, and the error message
  names the type to declare. javac
  errors on the inserted lines map back to clauses. One error can stop javac
  before it checks the rest, so clauses with errors are removed and the
  others compiled again until no clause has an error. Anchors match ignoring
  whitespace and comments, at token boundaries. `occurrence` counts matches
  in the whole method; without it, `line` picks the first match on that line.
  javac is run with English messages. If the checkout is
  missing, the unmodified file does not compile on its own, or the inserted
  code breaks the surrounding code, the result is unknown. An anchor that
  does not occur in the method is a fail.
- Assessor: one request per method with all its clauses, the Step 3 evidence
  view, any cited evidence not already shown, and the deterministic results.
  Per clause it reports six aspects (evidence support, intended behaviour,
  state usage, consistency, implementation requirement, null check), a
  verdict, an explanation and evidence IDs. It may revise a clause narrowly
  within the same field; the verdict then refers to the revision.
- Final checks: revised clauses rerun all deterministic checks. A clause is
  kept when it is supported and no check failed. An unknown result is kept
  and recorded; `--require-typecheck` drops it instead. Contradicted clauses
  and clauses with failed checks are rejected. Insufficient evidence, or no
  verdict, leaves a clause unresolved.
- Output per bug: `filtered-specs.yaml` and `filtered-evidence.yaml`, with
  kept clauses renumbered and only the ghosts that kept clauses use;
  `assessment-log.json`, with every clause's checks, verdict, revision,
  decision and new ID; and `summary.json`. When no clause survives,
  `fallback: true` tells Step 5 to use the backend's normal inputs.

## Step 5 — Supply specifications to repair backends

- A common input structure with method identities, filtered specs and
  necessary dependency context.
- Separate thin adapters for RepairAgent and ReInFix.
- Prompts only: no spec execution, no spec-violation feedback.
- If no spec survives filtering, use the backend's normal inputs and record
  the fallback.

Output: working integrations for both backends.

Implementation:

- Common input (`specrepair/backend.py`;
  `python -m specrepair.backend STEPS12 STEP3 STEP4 BUG... --output DIR`).
  For each bug, `DIR/<bug>/<config>.json` holds:
  - the method identities (signature, file, lines, declaration) and each
    method's spec;
  - the dependency context: selected methods with rank, executed or not,
    distance and reasons; the relations among them (runtime calls marked);
    the failing tests and where they fail; and the code of the selected
    methods, most closely related first, up to 3,000 characters each and
    12,000 in total (`SPECREPAIR_DEP_CODE_CHARS`);
  - the rendered prompt section, and `fallback` / `fallback_reason`.

  It is built once per bug and read by both backends through the stdlib-only
  `specrepair/backend_inputs.py` (`SPECREPAIR_BACKEND_INPUTS` points at
  `DIR`). The prompt section states that the specs are evidence-based, not
  proven, and that the method selection is not a fault localization.
- RepairAgent (`repair_agent/autogpt/specrepair_adapter.py`): new `spec_level`
  values `informal_plan`, `informal_plan_deps`, `generated_specs`,
  `filtered_specs` in `ablation_study.py`. They are run with
  `run_on_ablation_defects4j.sh` and
  `experimental_setups/specrepair/hyperparams_<config>.json`, which are
  identical except for `spec_level`. The text goes into `spec_section`.
- ReInFix (`src/spec_integration/specrepair_inputs.py`): new `--mode` values
  `informal_plan_deps`, `generated_specs`, `filtered_specs`; `informal_plan`
  is the existing `spec` mode. Both the single-function and multi-function
  pipelines inject the text at the ReAct analysis and the patch generation
  prompts. The spec modes use their own headers instead of "Verified
  Behavioral Spec".
- No formal spec: a spec configuration does not run a bug that has no spec,
  since the run would be the same as the no-spec control run. `run-step6.sh`
  leaves such bugs out, and the adapters also refuse them, recording a spec
  failure with reason `NO_SPEC`. The Step 6 report uses the control result
  for those bugs. A missing input file is also recorded as a spec failure.
  `bug_results.jsonl` records the configuration and the injected size.

## Step 6 — Run a small comparison

Per backend, four configurations:

| Configuration | Context added to the backend's normal input |
|---|---|
| Informal plan | Existing informal plan |
| Informal plan + dependencies | Informal plan plus the extracted dependency context |
| Generated specs | Unfiltered generated specs plus the same dependency context |
| Filtered specs | Filtered specs plus the same dependency context |

Within a backend: same bugs, model and repair budget across configurations.
Across backends: common bug set and reporting format wherever feasible.
Record input size, generation/filtering outcomes, repair results and
representative failures. Generated and filtered specs are produced once and
reused by both backends; there is no per-backend spec pipeline.

Implementation:

- `scripts/run-steps345.sh STEPS12 OUT BUGS` runs Steps 3–5.
- `scripts/run-step6.sh BUGS OUT/backend-inputs MODEL STEP6_OUT [both|repairagent|reinfix] [sf|mf]`
  runs every backend under the four configurations plus `baseline`, the
  no-spec control group, with the same model and budget. It writes a
  manifest of experiment directories. The spec configurations run only the
  bugs that have a formal spec. The set of configurations can be changed with
  `CONFIGS`.
- `scripts/report-step6.py STEP6_OUT --specs OUT` writes
  `step6-report.json` and `step6-report.md`, with the same layout for both
  backends. Each backend is compared only with itself, over its baseline
  bugs. Spec configurations use the baseline outcome for bugs without a spec.
  The report contains:
  - per configuration: plausible fixes, runs, no-spec bugs, spec failures,
    injected characters, prompt tokens and cost;
  - a per-bug outcome matrix;
  - bugs whose outcome differs between two configurations that both ran
    them, as representative failures;
  - the Step 3/4 generation and filtering totals.

  "Plausible" means the patch passes the tests; correctness still needs a
  check against the developer fix.
- Known difference in inputs: the existing informal-plan generator reads
  Defects4J's buggy lines (ground-truth fault location), while Steps 1–4
  never do. Results of `informal_plan`/`informal_plan_deps` versus the spec
  configurations have to be read with that in mind.

## Specification format

Extended four-field YAML, one document per method. Field semantics:

| Field | Meaning | Evaluated at |
|---|---|---|
| `method` | Method identity: class, name, parameter types | — |
| `import` | Imports the fragments need (paper field) | — |
| `requires` | Entry requirements on the caller; empty unless evidence states them | Method entry |
| `pre-ghost` | Declarations capturing pre-state values (paper field) | Method entry |
| `post-ghost` | Declarations computed after a normal return; `ret` is the return value (paper field) | Normal return |
| `condition` | Boolean postcondition after a normal return (paper field) | Normal return |
| `signals` | Optional; documented exceptional termination: exception type and the input condition under which it is required | Exceptional exit |
| `internal-conditions` | Conditions that should hold when execution reaches a given internal location | Anchored statement |
| `insufficient_evidence` | Instead of all clause fields: the reason no clause is supported | — |

An internal condition has `location` (`file`, `method`, `anchor` code
fragment, `position` before/after, optional `line` or `occurrence`), `when`
(path or state condition, `true` if unrestricted) and `condition`. The
location only helps the generator, assessor and backend understand context;
it is not used for instrumentation. Evidence, IDs and assessment results are
separate metadata.

Three additions, found necessary when writing specs for real defects
(`data/spec-examples/`):

- **`binds`** (internal conditions): names the value of an expression in the
  anchor, e.g. a call result the code discards, so `when` and `condition` can
  refer to it. Requires `position: after`; the expression must occur in the
  anchor. (Mockito-28: the result of `thenInject()` is never stored.)
- **`checkable: false`** (any clause): the `when`/`condition`/`expr` text is
  a documented natural-language condition, not a Java expression.
  Deterministic checks skip it; the assessor judges it; it must link at least
  one documentation evidence item. (Gson-5: "date is not in the format
  [yyyy-MM-dd|...]".)
- **`insufficient_evidence: <reason>`** (per method): the explicit outcome when
  no clause is supported, instead of an empty spec. It excludes all clause
  fields, links the evidence that was considered, and tells Step 5 to fall
  back to normal inputs for that method. (Collections-26: the fault is which
  `readResolve` deserialization dispatches to, not a condition of the
  selected methods.)

Clause IDs are positional (`requires[1]`, `condition`, `internal[1]`,
`signals[1]`) unless a clause gives its own `id`. The evidence mapping is a
separate file: method → clause ID → evidence IDs from `context.json`.
`specrepair/spec.py` implements the format checks (fields, locations, `binds`,
`checkable`, `insufficient_evidence`, and a `requires` that syntactically
excludes a `signals` input); `specrepair/check.py` and `specrepair/assess.py`
add the Step 4 compile checks in context and the LLM assessment.

```yaml
method: "Example.process(String)"
import: |
  import java.util.Objects;
requires:
  - "input != null"
pre-ghost: |
  int oldSize = this.items.size();
post-ghost: |
  int newSize = this.items.size();
condition: |
  ret != null && newSize == oldSize + 1
internal-conditions:
  - location:
      file: "src/Example.java"
      method: "Example.process(String)"
      anchor: "node.getValue()"
      position: "before"
    when: "true"
    condition: "node != null"
  - location:
      file: "src/Example.java"
      method: "Example.process(String)"
      anchor: "this.queue.poll().merge(input)"
      position: "after"
    binds:
      merged: "this.queue.poll().merge(input)"
    when: "merged != null"
    condition: "this.items.contains(merged)"
signals:
  - exception: "java.text.ParseException"
    when: "input is not in the documented date format"
    checkable: false
---
method: "Example.reset()"
insufficient_evidence: "No documentation or caller states what reset() must preserve."
```

### Placing information correctly

- **Caller obligation** (documentation says a parameter must be non-null):
  `requires`.
- **Documented result** (return value, updated state): `condition` with ghosts.
- **Documented exception for an input** (e.g. "throws IllegalArgumentException
  if both arguments are null"): `signals`, and never also a `requires` that
  excludes that input.
- **Condition needed at a specific statement**, involving locals that are out
  of scope at return or holding only on one path: `internal-conditions`.

### Null checks

A comment such as `// node may be null when the key is absent` describes a
possible state; it is not a specification that `node != null`. Decide from
evidence:

- the interface requires the key to exist → `requires`;
- an absent key must yield a documented default → `condition`;
- an absent key must throw a documented exception → `signals`;
- nothing says how to handle it → no clause about it (or
  `insufficient_evidence` if nothing else is supported); do not choose
  return, throw or skip.

"Non-null before dereference" can be a safety condition, but it does not say
what the correct behavior is when the value is null. The assessor checks that
the two are not conflated.

First version: normal-return `condition`, `requires`, and
`internal-conditions`; `signals` only for clearly documented exceptions. No
full JML.

## Candidate improvements

From the Steps 1–2 run on 30 development bugs (v6: ground-truth method
selected for 23, top-3 for 20). Ground truth was used only for this
evaluation.

1. **Runtime call relations — implemented** (see Step 1, "Runtime call
   edges"). Motivated by Collections-26 (`readResolve` is called by the JVM
   during deserialization) and Mockito-28 (CGLIB proxies and reflective
   injection; candidate rank 91); possibly JacksonDatabind-77 (rank 331).
   Not yet re-evaluated on the development bugs.
2. **Larger method budget or smaller unexecuted reserve.** Raise
   `max_methods` from 12 to 20, or lower `unexecuted_share` from 0.25.
   Compress-21 (candidate rank 22) and Closure-57 (rank 10, pushed out by the
   reserved unexecuted slots) would be selected; 24/30 truth methods are in
   the candidate top 12 but only 23 are selected. Cost: longer prompts and
   about 1.7× Step 3–4 LLM calls with 20 methods. The reserve is part of the
   agreed Step 1 design, so changing it needs team agreement. Both are
   configuration only (`SPECREPAIR_MAX_METHODS`, `SPECREPAIR_UNEXECUTED_SHARE`).
   Decision for now: keep 12. TODO: during the experiments, run a small
   ablation on a random sample of bugs (e.g. 8 / 12 / 16 / 20 methods) and
   compare repair results, Step 3–4 cost and prompt size to choose the
   budget.

## Ownership

| Student | Shared pipeline | Backend |
|---|---|---|
| A | Steps 1–2: dependency analysis and input collection | Steps 5–6 for RepairAgent |
| B | Steps 3–4: spec generation and validation | Steps 5–6 for ReInFix |

Agree on shared input/output schemas and a few manual examples first. B
develops generation and validation on the examples while A implements input
collection; both develop adapters against sample specs.
