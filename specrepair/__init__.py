"""Specification-guided repair: shared pipeline (Steps 1-5).

Step 1 `methods.identify`: relevant methods from the failure location.
Step 2 `context.collect`: one structured context file per bug.
Step 3 `generate`: candidate specifications and clause-to-evidence mappings.
Step 4 `check` + `assess`: deterministic checks, LLM assessment, filtered specs.
Step 5 `backend`: the common backend input; `backend_inputs` is the stdlib-only
loader the RepairAgent and ReInFix adapters import.
"""
