"""ReInFix pipeline mode: baseline (original), spec-enabled, and the Step 6 comparison modes.

- ``baseline``:            original ReInFix, no added context;
- ``spec`` (alias ``informal_plan``): the existing informal plan (generate + verify);
- ``informal_plan_deps``:  the informal plan followed by the dependency context;
- ``generated_specs``:     Step 3 specs (unfiltered) + dependency context;
- ``filtered_specs``:      Step 4 filtered specs + dependency context.

The last three read the shared specrepair backend input
(``$SPECREPAIR_BACKEND_INPUTS``, see ``spec_integration/specrepair_inputs.py``).
All non-baseline modes use the spec checkout layout.
"""

from __future__ import annotations

import os
from typing import Any, Literal, Optional

PipelineMode = Literal["baseline", "spec", "informal_plan_deps", "generated_specs", "filtered_specs"]
DEFAULT_PIPELINE_MODE: PipelineMode = "spec"
BACKEND_INPUT_MODES = ("informal_plan_deps", "generated_specs", "filtered_specs")
VALID_MODES = frozenset({"baseline", "spec"} | set(BACKEND_INPUT_MODES))


def normalize_pipeline_mode(value: str | None) -> PipelineMode | None:
    """Return a canonical mode string, or None if invalid / empty."""
    if value is None:
        return None
    mode = value.strip().lower()
    if not mode:
        return None
    if mode in VALID_MODES:
        return mode  # type: ignore[return-value]
    aliases = {
        "reinfix": "baseline",
        "original": "baseline",
        "no_spec": "baseline",
        "nospec": "baseline",
        "without_spec": "baseline",
        "reinfix+spec": "spec",
        "with_spec": "spec",
        "spec_enabled": "spec",
        "informal_plan": "spec",
    }
    return aliases.get(mode)  # type: ignore[return-value]


def resolve_pipeline_mode(
    cli_mode: str | None = None,
    hyperparams: dict[str, Any] | None = None,
) -> PipelineMode:
    """Resolve mode: CLI > REINFIX_MODE env > hyperparams.pipeline_mode > default."""
    for candidate in (
        cli_mode,
        os.environ.get("REINFIX_MODE"),
        (hyperparams or {}).get("pipeline_mode"),
    ):
        if isinstance(candidate, str):
            mode = normalize_pipeline_mode(candidate)
            if mode is not None:
                return mode
    return DEFAULT_PIPELINE_MODE


def is_spec_enabled(mode: PipelineMode) -> bool:
    """Any mode that adds context (and uses the spec checkout layout)."""
    return mode != "baseline"


def runs_informal_plan(mode: PipelineMode) -> bool:
    """Modes that run the existing informal-plan generate + verify."""
    return mode in ("spec", "informal_plan_deps")


def reads_backend_input(mode: PipelineMode) -> bool:
    return mode in BACKEND_INPUT_MODES


def backend_name(mode: PipelineMode) -> str:
    if mode == "baseline":
        return "reinfix"
    return "reinfix+spec" if mode == "spec" else "reinfix+" + mode


def mode_label(mode: PipelineMode) -> str:
    if mode == "baseline":
        return "ReInFix (baseline)"
    return "ReInFix+spec" if mode == "spec" else "ReInFix+" + mode


def skipped_spec_result(max_attempts: int | None = None) -> dict[str, Any]:
    """Placeholder result when baseline mode skips generate+verify spec."""
    return {
        "success": False,
        "skipped": True,
        "spec_final_verdict": "SKIPPED",
        "failure_reason": None,
        "attempts_used": 0,
        "max_attempts": max_attempts,
        "prompt_section": "",
        "spec_verifier_summary": None,
    }
