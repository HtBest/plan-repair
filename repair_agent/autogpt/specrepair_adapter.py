"""Step 5 adapter: supply the shared specrepair backend input to RepairAgent.

Five ``spec_level`` values (``hyperparams`` of ``run_ablation.sh``), for the
Step 6 comparison:

- ``informal_plan``:      the existing informal plan (generate + verify), unchanged;
- ``informal_plan_deps``: the informal plan followed by the dependency context;
- ``generated_specs``:    Step 3 specs (unfiltered) + dependency context, no LLM call here;
- ``filtered_specs``:     Step 4 filtered specs + dependency context, no LLM call here;
- ``diagnosed_specs``:    the diagnosis-first spec section (specrepair.diagnose) + dependency context.

The inputs are read from ``$SPECREPAIR_BACKEND_INPUTS/<Project>-<id>/<level>.json``
(built by ``python -m specrepair.backend``, shared with ReInFix). They only
become prompt text in ``spec_section``; nothing is executed and there is no
spec-violation feedback. A spec level without any spec is not run (it would
equal the ``none`` control run, whose result Step 6 uses); it stops as a spec
failure with reason NO_SPEC.
A missing input file fails the run as a spec failure instead of silently
running the baseline.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable

from autogpt.logs import logger

SPECREPAIR_LEVELS = ("informal_plan", "informal_plan_deps", "generated_specs", "filtered_specs", "diagnosed_specs")


def _inputs():
    """The stdlib-only loader shared by both backends (specrepair/backend_inputs.py)."""
    root = os.environ.get("SPECREPAIR_ROOT") or str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from specrepair import backend_inputs

    return backend_inputs


def _bug(args, kwargs) -> tuple[str, str]:
    project = args[0] if args else kwargs.get("project_name")
    bug_index = args[1] if len(args) > 1 else kwargs.get("bug_index")
    return str(project), str(bug_index)


def _log(project: str, bug_index: str, level: str, result: dict) -> None:
    from autogpt.commands.spec_generator import _save_spec_log

    _save_spec_log(project, bug_index, "specrepair_{}_meta".format(level), json.dumps(result.get("specrepair"), indent=1))
    if result.get("prompt_section"):
        _save_spec_log(project, bug_index, "specrepair_{}_injected".format(level), result["prompt_section"])


def patched_generate_spec(original: Callable[..., dict], level: str, use_spec_verifier: bool,
                          use_self_clarification: bool) -> Callable[..., dict]:
    inputs = _inputs()

    def generate(*args, **kwargs) -> dict:
        project, bug_index = _bug(args, kwargs)
        max_attempts = kwargs.get("max_attempts")
        if level in (inputs.INFORMAL_PLAN, inputs.INFORMAL_PLAN_DEPS):
            kwargs["use_spec_verifier"] = use_spec_verifier
            kwargs["use_self_clarification"] = use_self_clarification
            result = original(*args, **kwargs)
            if level == inputs.INFORMAL_PLAN or not result.get("success"):
                return result
        try:
            data = inputs.load(project, bug_index, level)
        except (OSError, ValueError) as exc:
            logger.info("SPECREPAIR: no backend input for {}-{} ({}): {}".format(project, bug_index, level, exc))
            return inputs.failure_result(level, project, bug_index, str(exc), max_attempts)
        if level == inputs.INFORMAL_PLAN_DEPS:
            result = dict(result)
            result["prompt_section"] = inputs.with_dependencies(result.get("prompt_section", ""), data)
            result["specrepair"] = {"config": level, "fallback": False, "input": data.get("path"), "stats": data.get("stats")}
        else:
            result = inputs.spec_result(data, project, bug_index, max_attempts)
            if result["specrepair"]["fallback"]:
                # No formal spec: the repair would equal the no-spec control run, so it is not run (Step 6 reuses
                # the control result). The run stops as a spec failure with reason NO_SPEC.
                logger.info("SPECREPAIR: {} has no spec for {}-{}: {} — not run".format(
                    level, project, bug_index, result["specrepair"]["fallback_reason"]))
                result = inputs.no_spec_result(data, project, bug_index, max_attempts)
                _log(project, bug_index, level, result)
                return result
        logger.info("SPECREPAIR: level={} injected {} chars".format(level, len(result.get("prompt_section") or "")))
        _log(project, bug_index, level, result)
        return result

    return generate
