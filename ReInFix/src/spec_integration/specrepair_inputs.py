"""Step 5 adapter: supply the shared specrepair backend input to ReInFix.

Reads ``$SPECREPAIR_BACKEND_INPUTS/<Project>-<id>/<mode>.json`` (built once per
bug by ``python -m specrepair.backend`` and shared with RepairAgent) through
the stdlib-only loader ``specrepair/backend_inputs.py``.

- ``generated_specs`` / ``filtered_specs``: the spec section replaces the
  informal plan; no spec LLM call. Without any spec the repair is not run
  (it would equal the baseline run); the result is a spec failure NO_SPEC.
- ``informal_plan_deps``: the dependency context is appended to the informal plan.

Specs only reach the ReAct and patch-generation prompts; nothing is executed
and there is no spec-violation feedback. Patch validation is unchanged.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from paths import reinfix_root


def _inputs():
    root = os.environ.get("SPECREPAIR_ROOT") or str(reinfix_root().parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    from specrepair import backend_inputs

    return backend_inputs


def backend_input_spec_result(mode: str, project: str, bug_index: str, max_attempts: int | None = None) -> dict[str, Any]:
    """generated_specs / filtered_specs: a spec result built from the shared backend input."""
    inputs = _inputs()
    try:
        data = inputs.load(project, bug_index, mode)
    except (OSError, ValueError) as exc:
        return inputs.failure_result(mode, project, bug_index, str(exc), max_attempts)
    if data.get("fallback"):
        # No formal spec: not run, Step 6 uses the no-spec (baseline) result for this bug.
        return inputs.no_spec_result(data, project, bug_index, max_attempts)
    return inputs.spec_result(data, project, bug_index, max_attempts)


def informal_plan_with_dependencies(spec_result: dict[str, Any], project: str, bug_index: str) -> dict[str, Any]:
    """informal_plan_deps: the accepted informal plan followed by the dependency context."""
    inputs = _inputs()
    try:
        data = inputs.load(project, bug_index, inputs.INFORMAL_PLAN_DEPS)
    except (OSError, ValueError) as exc:
        failed = inputs.failure_result(inputs.INFORMAL_PLAN_DEPS, project, bug_index, str(exc), spec_result.get("max_attempts"))
        return {**spec_result, **{k: failed[k] for k in ("success", "error", "failure_reason", "specrepair")}}
    result = dict(spec_result)
    result["prompt_section"] = inputs.with_dependencies(spec_result.get("prompt_section", ""), data)
    result["specrepair"] = {"config": inputs.INFORMAL_PLAN_DEPS, "fallback": False, "input": data.get("path"), "stats": data.get("stats")}
    return result
