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
"insufficient evidence" with no spec is an allowed outcome. Generate directly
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

An internal condition has `location` (`file`, `method`, `anchor` code
fragment, `position` before/after, optional `line` or `occurrence`), `when`
(path or state condition, `true` if unrestricted) and `condition`. The
location only helps the generator, assessor and backend understand context;
it is not used for instrumentation. Evidence, IDs and assessment results are
separate metadata.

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
- nothing says how to handle it → mark insufficient evidence; do not choose
  return, throw or skip.

"Non-null before dereference" can be a safety condition, but it does not say
what the correct behavior is when the value is null. The assessor checks that
the two are not conflated.

First version: normal-return `condition`, `requires`, and
`internal-conditions`; `signals` only for clearly documented exceptions. No
full JML.

## Ownership

| Student | Shared pipeline | Backend |
|---|---|---|
| A | Steps 1–2: dependency analysis and input collection | Steps 5–6 for RepairAgent |
| B | Steps 3–4: spec generation and validation | Steps 5–6 for ReInFix |

Agree on shared input/output schemas and a few manual examples first. B
develops generation and validation on the examples while A implements input
collection; both develop adapters against sample specs.
