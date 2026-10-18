from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

from . import SCHEMA_VERSION


class Status(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass
class Check:
    clause_id: str
    check: str
    status: Status
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class Evidence:
    id: str
    kind: str
    text: str
    file: str = ""
    line: int | None = None


@dataclass
class TestExpectation:
    __test__ = False
    id: str
    method: str
    inputs: dict[str, Any]
    expected: Any = None
    expected_exception: str | None = None
    old_state: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    tolerance: float = 0.0
    evidence_id: str = ""
    status: str = "RESOLVED"
    criterion: dict[str, Any] = field(default_factory=dict)
    unknown_reason: str = ""


@dataclass
class EvidenceBundle:
    bug_id: str
    workspace: str
    source_roots: list[str]
    methods: list[str]
    evidence: list[Evidence]
    expectations: list[TestExpectation] = field(default_factory=list)
    classpath: list[str] = field(default_factory=list)
    test_classpath: list[str] = field(default_factory=list)
    entrypoints: list[str] = field(default_factory=list)
    stacktrace: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION


@dataclass
class Clause:
    id: str
    kind: str
    expression: str
    evidence_ids: list[str]
    requirement_id: str
    exception_type: str | None = None


@dataclass
class Behavior:
    id: str
    method: str
    kind: str
    clauses: list[Clause]


@dataclass
class FormalSpecBundle:
    behaviors: list[Behavior]
    required_requirements: list[str]
    explanation: str = ""
    schema_version: str = SCHEMA_VERSION

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FormalSpecBundle":
        if not isinstance(data, dict) or data.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ValueError("Unsupported contract schema")
        if not isinstance(data.get("behaviors"), list) or not data["behaviors"]:
            raise ValueError("At least one behavior is required")
        requirements = data.get("required_requirements")
        if not isinstance(requirements, list) or not requirements or not all(isinstance(x, str) and x for x in requirements):
            raise ValueError("Declare nonempty required_requirements")
        ids: set[str] = set()
        behaviors = [];behavior_ids=set()
        for raw in data["behaviors"]:
            if not isinstance(raw.get('id'),str) or not raw['id'] or raw['id'] in behavior_ids:raise ValueError('Behavior IDs must be nonempty and unique')
            behavior_ids.add(raw['id'])
            if raw.get("kind") not in ("normal_behavior", "exceptional_behavior", "behavior"):
                raise ValueError("Unsupported behavior kind")
            if not isinstance(raw.get("method"), str) or not raw["method"]:
                raise ValueError("Behavior needs a fully qualified method")
            clauses = []
            for c in raw.get("clauses", []):
                if c.get("kind") not in ("requires", "ensures", "signals", "assignable"):
                    raise ValueError("Unsupported clause kind")
                if not isinstance(c.get("id"), str) or not c["id"] or c["id"] in ids:
                    raise ValueError("Clause IDs must be nonempty and unique")
                ids.add(c["id"])
                if not isinstance(c.get("expression"), str) or not c["expression"].strip():
                    raise ValueError("Clause expression is missing")
                if not isinstance(c.get("evidence_ids"), list) or not c["evidence_ids"]:
                    raise ValueError("Each clause requires evidence IDs")
                if c.get("requirement_id") not in requirements:
                    raise ValueError("Clause " + c["id"] + " refers to undeclared requirement " + str(c.get("requirement_id")) + "; declared: " + ', '.join(requirements))
                clauses.append(Clause(**c))
            if not clauses:
                raise ValueError("Empty behavior")
            post_kinds = ('ensures', 'signals') if raw['kind']=='behavior' else ('ensures',) if raw['kind']=='normal_behavior' else ('signals',)
            if any(not any(c.kind==kind for c in clauses) for kind in post_kinds):
                raise ValueError('Behavior ' + raw['id'] + ' needs ' + ' and '.join(post_kinds) + ' outcome clauses')
            if raw['kind']=='exceptional_behavior' and len([c for c in clauses if c.kind=='signals'])!=1:
                raise ValueError('Version 1 supports one explicit exception type per behavior')
            behaviors.append(Behavior(raw["id"], raw["method"], raw["kind"], clauses))
        return cls(behaviors, requirements, data.get("explanation", ""))


@dataclass
class DependencySlice:
    criterion: dict[str, Any]
    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    coverage: list[str] = field(default_factory=list)
    unknowns: list[str] = field(default_factory=list)
    tool: str = "WALA 1.6.10"
    status: str = "UNKNOWN"
    schema_version: str = SCHEMA_VERSION
    configuration: dict[str,Any] = field(default_factory=dict)


@dataclass
class ValidationReport:
    checks: list[Check] = field(default_factory=list)
    accepted: bool = False
    uncovered_requirements: list[str] = field(default_factory=list)


def to_dict(value: Any) -> dict[str, Any]:
    return asdict(value)


def evidence_from_dict(data: dict[str, Any]) -> EvidenceBundle:
    values = dict(data)
    values["evidence"] = [Evidence(**x) for x in values["evidence"]]
    values["expectations"] = [TestExpectation(**x) for x in values.get("expectations", [])]
    return EvidenceBundle(**values)
