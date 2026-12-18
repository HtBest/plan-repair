"""Utilities for the json_fixes package."""
import ast
import json
import os.path
from json_repair import repair_json
from typing import Any, Literal

from jsonschema import Draft7Validator

from autogpt.config import Config
from autogpt.logs import logger

LLM_DEFAULT_RESPONSE_FORMAT = "llm_response_format_1"


def extract_dict_from_response(response_content: str) -> dict[str, Any]:
    # Sometimes the response includes the JSON in a code block with ```
    start_triple_quote = response_content.find("```")
    if start_triple_quote != -1:
        response_content = response_content[start_triple_quote:]
        end_triple_quote = response_content[3:].find("```")
        if end_triple_quote != -1:
            response_content = response_content[:end_triple_quote+3]
            if response_content.startswith('json'):
                response_content = response_content[4:]
            response_content = "\n".join(response_content.split("\n")[1:])
            
        """if response_content.startswith("```") and response_content.endswith("```"):
            response_content = response_content.split("\n")[1:]
            for i in range(len(response_content)-1, 0, -1):
                if response_content[i]=="```":
                    response_content = response_content[:i]
                    break
            response_content = "\n".join(response_content)"""
            # Discard the first and last ```, then re-join in case the response naturally included ```
            #response_content = "```".join(response_content.split("```")[1:-1])

    # Repair malformed JSON before parsing (trailing commas, single quotes, etc.)
    response_content = repair_json(response_content)

    if not response_content or not response_content.strip():
        return {}

    # Try json.loads first (handles null/true/false correctly).
    # Fall back to ast.literal_eval for Python-dict-style responses (single quotes, etc.).
    try:
        result = json.loads(response_content)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    try:
        result = ast.literal_eval(response_content)
        if isinstance(result, dict):
            return result
    except BaseException:
        pass

    logger.debug(f"Could not parse response as dict: {response_content[:200]}")
    return {}


# Top-level keys of a response that are never command arguments.
RESPONSE_KEYS = {"command", "next_command", "thoughts", "thought", "reasoning", "text", "plan", "criticism", "speak",
                 "observations", "hypothesis", "summary", "reflection"}
# Keys never used to recognise a command from its arguments.
_INFER_IGNORE = {"project_name", "bug_index", "thoughts", "thought", "reasoning"}


def _command_interface() -> dict[str, Any]:
    try:
        with open("commands_interface.json") as cif:
            interface = json.load(cif)
        return interface if isinstance(interface, dict) else {}
    except Exception:
        return {}


def _command_args(name: str) -> set[str]:
    ref = _command_interface().get(name)
    return set(ref) if isinstance(ref, (dict, list)) else set()


def _infer_command_from_args(args: dict[str, Any]) -> str | None:
    """Some models (e.g. GPT) emit only the arguments, with no command name:
    {"project_name": ..., "bug_index": ..., "changes_dicts": [...]}. Infer the command when
    the argument keys match exactly one command in commands_interface.json."""
    keys = {k for k in args if k not in _INFER_IGNORE}
    if not keys:
        return None
    matches = [name for name, ref in _command_interface().items()
               if keys == {a for a in ref if a not in _INFER_IGNORE}]
    return matches[0] if len(matches) == 1 else None


def normalize_llm_response_dict(raw: dict[str, Any], log: bool = True) -> dict[str, Any]:
    """Coerce common alternate LLM JSON shapes into the RepairAgent schema.

    Some models return {"command": "read_range", "params": {...}} instead of
    {"thoughts": "...", "command": {"name": "read_range", "args": {...}}}.
    """
    if not isinstance(raw, dict) or not raw:
        return {"thoughts": "Proceeding with the next repair step.", "command": {"name": "missing_command", "args": {}}}

    data = dict(raw)

    nested = data.get("next_command")
    if isinstance(nested, dict):
        for key, value in nested.items():
            if key not in data or data[key] in (None, "", {}):
                data[key] = value

    extra_args: dict[str, Any] = {}
    for key in ("params", "arguments", "parameters"):
        value = data.pop(key, None)
        if isinstance(value, dict):
            extra_args.update(value)

    thoughts = data.get("thoughts") or data.get("reasoning") or data.get("thought")
    if not thoughts:
        thoughts = "Proceeding with the next repair step."

    cmd = data.get("command")
    if isinstance(cmd, str):
        # {"command": "read_range", "project_name": ..., ...}: arguments flat next to the command name
        # (unknown keys are dropped later against commands_interface.json).
        # A response key that is also an argument of this command (express_hypothesis's "hypothesis") is kept.
        own = _command_args(cmd)
        flat = {k: v for k, v in data.items() if k not in RESPONSE_KEYS or (k in own and k != "command")}
        command = {"name": cmd, "args": {**flat, **extra_args}}
    elif isinstance(cmd, dict):
        name = cmd.get("name") or cmd.get("command")
        args = cmd.get("args")
        if not isinstance(args, dict):
            args = {}
        for alt_key in ("params", "arguments", "parameters"):
            alt = cmd.get(alt_key)
            if isinstance(alt, dict):
                args = {**alt, **args}
        args = {**extra_args, **args}
        if isinstance(name, str) and name:
            command = {"name": name, "args": args}
        else:
            command = {"name": "missing_command", "args": args}
    else:
        # No command name: arguments only, at top level or under params/arguments/parameters.
        candidate = {k: v for k, v in data.items() if k not in RESPONSE_KEYS or k == "hypothesis"}
        candidate.update(extra_args)
        inferred = _infer_command_from_args(candidate)
        if inferred:
            command = {"name": inferred, "args": candidate}
        else:
            command = {"name": "missing_command", "args": dict(extra_args)}

    if "args" not in command or not isinstance(command["args"], dict):
        command["args"] = {}

    normalized = {"thoughts": str(thoughts), "command": command}
    if log and normalized != {"thoughts": data.get("thoughts"), "command": data.get("command")}:
        logger.info(
            "Normalized alternate LLM response format to command.name/args "
            "(command={})".format(command.get("name"))
        )
    return normalized


def llm_response_schema(
    config: Config, schema_name: str = LLM_DEFAULT_RESPONSE_FORMAT
) -> dict[str, Any]:
    filename = os.path.join(os.path.dirname(__file__), f"{schema_name}.json")
    with open(filename, "r") as f:
        try:
            json_schema = json.load(f)
        except Exception as e:
            raise RuntimeError(f"Failed to load JSON schema: {e}")
    if config.openai_functions:
        del json_schema["properties"]["command"]
        json_schema["required"].remove("command")
    return json_schema


def validate_dict(
    object: object, config: Config, schema_name: str = LLM_DEFAULT_RESPONSE_FORMAT
) -> tuple[Literal[True], None] | tuple[Literal[False], list]:
    """
    :type schema_name: object
    :param schema_name: str
    :type json_object: object

    Returns:
        bool: Whether the json_object is valid or not
        list: Errors found in the json_object, or None if the object is valid
    """
    schema = llm_response_schema(config, schema_name)
    validator = Draft7Validator(schema)

    if errors := sorted(validator.iter_errors(object), key=lambda e: e.path):
        for error in errors:
            logger.debug(f"JSON Validation Error: {error}")

        if config.debug_mode:
            logger.error(json.dumps(object, indent=4))
            logger.error("The following issues were found:")

            for error in errors:
                logger.error(f"Error: {error.message}")
        return False, errors

    logger.debug("The JSON object is valid.")

    return True, None
