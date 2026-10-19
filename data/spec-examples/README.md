Hand-written specifications in the extended format (see PROJECT_PLAN.md,
"Specification format") for bugs in the Steps 1-2 development set. Each
`<bug>.spec.yaml` holds one or more method specs; `<bug>.evidence.yaml` maps
method -> clause ID -> evidence IDs of that bug's `context.json`. They are
format references for Steps 3-5, not ground truth.

| Bug | Shows |
|---|---|
| Lang-35 | `signals` for a documented exception, ghosts, no conflicting `requires` |
| Csv-11 | null-check rule: no clause for undocumented null handling |
| Gson-5 | `checkable: false` for a documented natural-language condition |
| Mockito-28 | internal condition in a callee with `binds` naming an unnamed call result |
| Collections-26 | `insufficient_evidence` with a reason |
