"""Read typed prerequisite records without encoding policy inside task IDs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import yaml

from .blueprint_edges import blueprint_id
from .exceptions import ValidationError
from .models import DependencyPolicy, TaskDependency

if TYPE_CHECKING:
    from .models import BlueprintItem

__all__ = [
    "BlueprintParseError",
    "MarkdownDependencies",
    "load_json",
    "load_yaml",
    "markdown_id",
    "structured_dependencies",
]


class BlueprintParseError(Exception):
    """A Blueprint diagnostic with optional source location and repair guidance."""

    def __init__(
        self,
        message: str,
        source: str | None = None,
        line: int | None = None,
        code: str | None = None,
        suggestion: str | None = None,
        task_id: str | None = None,
    ) -> None:
        self.source = source
        self.line = line
        self.code = code
        self.suggestion = suggestion
        self.task_id = task_id
        super().__init__(
            message + (f" (at {source}:{line})" if source and line else "")
        )


def _invalid(message: str, source: str | None, line: int | None) -> BlueprintParseError:
    return BlueprintParseError(
        message,
        source,
        line,
        code="BP-PARSE-007",
        suggestion="Indent policy and artifact_key under each dependency ID.",
    )


class _UniqueLoader(yaml.SafeLoader):
    """Avoid losing a prerequisite when a mapping repeats a field."""

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(node.value) != len(mapping):
            raise yaml.YAMLError("Duplicate Blueprint field")
        return mapping


def load_yaml(content: str, source: str | None) -> Any:
    """Load safe YAML without last-write-wins mappings."""
    try:
        return yaml.load(content, Loader=_UniqueLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise BlueprintParseError(f"Invalid YAML: {exc}", source) from exc


def load_json(content: str, source: str | None) -> Any:
    """Load JSON with the same uniqueness constraint as YAML."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        mapping = dict(pairs)
        if len(mapping) != len(pairs):
            raise _invalid("Duplicate Blueprint field", source, None)
        return mapping

    try:
        return json.loads(content, object_pairs_hook=unique)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise BlueprintParseError(f"Invalid JSON: {exc}", source) from exc


def _id(value: object, source: str | None, line: int | None) -> str:
    try:
        return blueprint_id(value)
    except ValidationError as exc:
        raise _invalid(str(exc), source, line) from exc


def markdown_id(value: str, source: str | None, line: int) -> str:
    """Read exactly one bare or bracketed task ID."""
    raw = value.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1]
    return _id(raw, source, line)


def _typed(raw: object, source: str | None, line: int | None) -> TaskDependency:
    if not isinstance(raw, dict) or raw.keys() - {"task_id", "policy", "artifact_key"}:
        raise _invalid(
            "Expected a dependency spec with task_id and policy", source, line
        )
    name = _id(raw.get("task_id"), source, line)
    policy = raw.get("policy")
    if not policy:
        raise _invalid(f"Dependency spec for {name} requires policy", source, line)
    try:
        resolved = DependencyPolicy(policy)
    except ValueError as exc:
        raise BlueprintParseError(
            "Unknown dependency policy",
            source,
            line,
            code="BP-PARSE-003",
            suggestion="Use completion_required, review_ready_ok or artifact_ready.",
            task_id=name,
        ) from exc
    key = raw.get("artifact_key")
    if resolved == DependencyPolicy.ARTIFACT_READY:
        if not isinstance(key, str) or not key.strip() or key != key.strip():
            raise BlueprintParseError(
                f"artifact_ready dependency for {name} requires artifact_key",
                source,
                line,
                code="BP-PARSE-004",
                suggestion=f"Add a nonempty artifact_key for task_id <{name}>.",
                task_id=name,
            )
    elif key is not None:
        raise _invalid("Only artifact_ready may specify artifact_key", source, line)
    return TaskDependency(name, resolved, key)


def _record(
    seen: dict[str, TaskDependency],
    edge: TaskDependency,
    source: str | None,
    line: int | None,
) -> None:
    name = edge.task_id
    if seen.setdefault(name, edge) != edge:
        raise BlueprintParseError(
            f"conflicting dependency spec for task_id {name}",
            source,
            line,
            code="BP-PARSE-006",
            suggestion=f"Keep one policy for task_id <{name}>.",
            task_id=name,
        )


def structured_dependencies(
    data: dict[str, Any],
    source: str | None,
) -> tuple[list[str], list[TaskDependency]]:
    """Read both legacy plain-ID fields and the YAML/JSON structured list."""
    plain: list[str] = []
    seen: dict[str, TaskDependency] = {}
    for field_name in ("depends_on", "dependencies", "dependency_specs"):
        values = data.get(field_name, [])
        if not isinstance(values, list):
            raise _invalid(f"{field_name} must be a list", source, None)
        if field_name == "dependency_specs":
            for raw in values:
                _record(seen, _typed(raw, source, None), source, None)
        else:
            plain.extend(_id(value, source, None) for value in values)
    return plain, list(seen.values())


@dataclass
class MarkdownDependencies:
    """One indented Depends list or the older separate Dependency Specs list."""

    item: BlueprintItem
    source: str | None
    header: int
    indent: int
    explicit: bool
    _record_line: int = 0
    _record_indent: int = 0
    _fields: dict[str, str] = field(default_factory=dict)
    _seen: dict[str, TaskDependency] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._seen = {edge.task_id: edge for edge in self.item.dependency_specs}

    def consume(self, text: str, line: int, indent: int) -> None:
        """Consume an ID bullet or fields directly under its owning bullet."""
        bullet = re.fullmatch(r"-\s+(.+)", text.strip())
        if bullet:
            self._finish_record()
            if self._record_indent and self._record_indent != indent:
                raise _invalid("Misaligned dependency ID", self.source, line)
            raw = bullet.group(1)
            if self.explicit:
                start = re.fullmatch(r"task_id:\s*(.+)", raw, re.IGNORECASE)
                if not start:
                    raise _invalid(
                        "Dependency spec requires task_id", self.source, line
                    )
                raw = start.group(1)
            name = markdown_id(raw, self.source, line)
            if self.explicit and name not in self.item.depends_on:
                raise BlueprintParseError(
                    f"Dependency spec task_id {name} must also appear in Depends",
                    self.source,
                    line,
                    code="BP-PARSE-005",
                    suggestion=f"Add <{name}> under Depends for this task.",
                    task_id=name,
                )
            if not self.explicit:
                self.item.depends_on.append(name)
            self._record_line, self._record_indent = line, indent
            self._fields = {"task_id": name}
            return
        key, separator, value = text.strip().partition(":")
        if (
            not separator
            or not self._record_line
            or indent != self._record_indent + 2
            or key not in {"policy", "artifact_key"}
            or key in self._fields
        ):
            raise _invalid(
                "Unknown, misplaced or duplicate dependency field", self.source, line
            )
        value = value.strip()
        if len(value) >= 2 and value[0] in {"'", '"'} and value[0] == value[-1]:
            value = value[1:-1]
        self._fields[key] = value

    def _finish_record(self) -> None:
        if not self._fields or (not self.explicit and len(self._fields) == 1):
            return
        edge = _typed(self._fields, self.source, self._record_line)
        _record(self._seen, edge, self.source, self._record_line)

    def finish(self) -> None:
        """Close only a nonempty section and defer defaulting until task end."""
        if not self._record_line:
            raise _invalid(
                "Expected indented dependency entries", self.source, self.header
            )
        self._finish_record()
        self.item.dependency_specs = list(self._seen.values())
