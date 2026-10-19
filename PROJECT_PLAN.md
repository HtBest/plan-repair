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

## Step 5 — Supply specifications to repair backends

- A common input structure with method identities, filtered specs and
  necessary dependency context.
- Separate thin adapters for RepairAgent and ReInFix.
- Prompts only: no spec execution, no spec-violation feedback.
- If no spec survives filtering, use the backend's normal inputs and record
  the fallback.

Output: working integrations for both backends.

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
excludes a `signals` input); Step 4 adds Java parsing, scope and the LLM
assessment.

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

## Candidate improvements (not yet implemented)

From the Steps 1–2 run on 30 development bugs (v6: ground-truth method
selected for 23, top-3 for 20). Ground truth was used only for this
evaluation.

1. **Runtime call relations.** Record caller→callee pairs while the failing
   test runs (e.g. a JVMTI/agent-based method-entry trace, or JFR stack
   samples) and add them to the static call graph. Reflection,
   serialization callbacks and generated proxies are invisible to WALA today:
   Collections-26 (`readResolve` is called by the JVM during
   deserialization; in no neighbourhood) and Mockito-28 (CGLIB proxies and
   reflective injection; candidate rank 91). Possibly also JacksonDatabind-77
   (rank 331). Cost: a Java agent plus a merge step, roughly 1–2 days; test
   runs get slower. Risk: dynamic edges add executed but irrelevant methods,
   so they should carry their own (higher) distance cost.
2. **Larger method budget or smaller unexecuted reserve.** Raise
   `max_methods` from 12 to 20, or lower `unexecuted_share` from 0.25.
   Compress-21 (candidate rank 22) and Closure-57 (rank 10, pushed out by the
   reserved unexecuted slots) would be selected; 24/30 truth methods are in
   the candidate top 12 but only 23 are selected. Cost: longer prompts and
   about 1.7× Step 3–4 LLM calls with 20 methods. The reserve is part of the
   agreed Step 1 design, so changing it needs team agreement. Both are
   configuration only (`SPECREPAIR_MAX_METHODS`, `SPECREPAIR_UNEXECUTED_SHARE`).

## Ownership

| Student | Shared pipeline | Backend |
|---|---|---|
| A | Steps 1–2: dependency analysis and input collection | Steps 5–6 for RepairAgent |
| B | Steps 3–4: spec generation and validation | Steps 5–6 for ReInFix |

Agree on shared input/output schemas and a few manual examples first. B
develops generation and validation on the examples while A implements input
collection; both develop adapters against sample specs.
