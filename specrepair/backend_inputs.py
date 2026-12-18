"""Step 5 — reading the common backend input from a repair backend.

Standard library only: RepairAgent and ReInFix import this module from their
own environments (with the repository root on sys.path) without installing
the specrepair package. The inputs themselves are built once per bug by
`python -m specrepair.backend` and shared by both backends; there is no
per-backend spec pipeline.

Configurations (Step 6):

- informal_plan:       the backend's existing informal plan; nothing is read here.
- informal_plan_deps:  the informal plan plus the dependency context.
- generated_specs:     Step 3 candidate specs plus the dependency context.
- filtered_specs:      Step 4 filtered specs plus the dependency context.
- diagnosed_specs:     the diagnosis-first specification section (specrepair.diagnose) plus the
                       dependency context.

When a spec configuration has no spec (`fallback: true`), the repair is not
run: it would be the same as the no-spec control run, whose result Step 6
uses for that bug. The backend records a spec failure with reason NO_SPEC.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

ENV = "SPECREPAIR_BACKEND_INPUTS"
SCHEMA = "specrepair-backend-input/1"
INFORMAL_PLAN = "informal_plan"
INFORMAL_PLAN_DEPS = "informal_plan_deps"
GENERATED_SPECS = "generated_specs"
FILTERED_SPECS = "filtered_specs"
DIAGNOSED_SPECS = "diagnosed_specs"
CONFIGS = (INFORMAL_PLAN, INFORMAL_PLAN_DEPS, GENERATED_SPECS, FILTERED_SPECS, DIAGNOSED_SPECS)
SPEC_CONFIGS = (GENERATED_SPECS, FILTERED_SPECS, DIAGNOSED_SPECS)
NO_SPEC = "NO_SPEC"   # failure reason when a spec configuration has no spec and the repair is not run


def bug_key(project: str, bug_index: Any) -> str:
    return "{}-{}".format(project, bug_index)


def input_path(project: str, bug_index: Any, config: str, root: Optional[str] = None) -> Path:
    base = root or os.environ.get(ENV)
    if not base:
        raise FileNotFoundError("{} is not set: point it at the output of `python -m specrepair.backend`".format(ENV))
    return Path(base) / bug_key(project, bug_index) / (config + ".json")


def load(project: str, bug_index: Any, config: str, root: Optional[str] = None) -> dict:
    """The backend input of one bug and configuration (raises FileNotFoundError / ValueError)."""
    if config not in CONFIGS or config == INFORMAL_PLAN:
        raise ValueError("no backend input file for configuration {!r}".format(config))
    path = input_path(project, bug_index, config, root)
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("schema") != SCHEMA or data.get("config") != config:
        raise ValueError("{} is not a {} input for {}".format(path, SCHEMA, config))
    data["path"] = str(path)
    return data


def spec_result(data: dict, project: str, bug_index: Any, max_attempts: Optional[int] = None) -> dict:
    """A result in the shape both backends' `generate_spec` callers and recorders expect."""
    fallback = bool(data.get("fallback"))
    stats = data.get("stats") or {}
    verdict = "FALLBACK" if fallback else {GENERATED_SPECS: "GENERATED", FILTERED_SPECS: "FILTERED", DIAGNOSED_SPECS: "DIAGNOSED"}.get(data["config"], "CONTEXT")
    summary = "{}: {} methods with specs, {} clauses, {} prompt chars{}".format(
        data["config"], stats.get("methods_with_spec", 0), stats.get("clauses", 0), stats.get("prompt_chars", 0),
        "; fallback: " + str(data.get("fallback_reason")) if fallback else "")
    return {
        "success": True,
        "spec_json": None,
        "prompt_section": "" if fallback else (data.get("prompt_section") or ""),
        "error": None,
        "failure_reason": None,
        "attempts_used": 0,
        "attempts": [],
        "max_attempts": max_attempts,
        "project_name": project,
        "bug_index": str(bug_index),
        "spec_final_verdict": verdict,
        "spec_verifier_summary": summary,
        "specrepair": {"config": data["config"], "fallback": fallback, "fallback_reason": data.get("fallback_reason"),
                       "input": data.get("path"), "stats": stats},
    }


def no_spec_result(data: dict, project: str, bug_index: Any, max_attempts: Optional[int] = None) -> dict:
    """A spec configuration without any spec: the backend does not run the repair (it would equal the no-spec control)."""
    result = spec_result(data, project, bug_index, max_attempts)
    result.update(success=False, failure_reason=NO_SPEC, spec_final_verdict=NO_SPEC)
    return result


def failure_result(config: str, project: str, bug_index: Any, error: str, max_attempts: Optional[int] = None) -> dict:
    """The backend input is missing or unreadable: the run is recorded as a spec failure, not run as baseline."""
    return {
        "success": False,
        "spec_json": None,
        "prompt_section": "",
        "error": error,
        "failure_reason": "BACKEND_INPUT_MISSING",
        "attempts_used": 0,
        "attempts": [],
        "max_attempts": max_attempts,
        "project_name": project,
        "bug_index": str(bug_index),
        "spec_final_verdict": "FAILED",
        "spec_verifier_summary": "{}: {}".format(config, error),
        "specrepair": {"config": config, "fallback": None, "error": error},
    }


def with_dependencies(informal_plan_section: str, data: dict) -> str:
    """The informal plan followed by the dependency context (informal_plan_deps)."""
    dependencies = (data.get("prompt_section") or "").strip()
    plan = (informal_plan_section or "").strip()
    return plan + ("\n\n" + dependencies if dependencies else "")
