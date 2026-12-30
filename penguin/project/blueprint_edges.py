"""One conservative representation of plain and typed Blueprint dependencies."""

from __future__ import annotations

import re

from .exceptions import ValidationError
from .models import DependencyPolicy, TaskDependency

__all__ = ["blueprint_id", "merge_edges"]

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]+")


def blueprint_id(value: object) -> str:
    """Accept a bare task reference, without hidden policy text."""
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValidationError("Expected a plain Blueprint task ID")
    return value


def merge_edges(
    plain: list[str], typed: list[TaskDependency]
) -> tuple[list[str], list[TaskDependency]]:
    """Override only the referenced edge. Preserve every other prerequisite."""
    if not isinstance(plain, list) or not isinstance(typed, list):
        raise ValidationError("Blueprint dependencies must be lists")
    ids = dict.fromkeys(blueprint_id(name) for name in plain)
    overrides: dict[str, TaskDependency] = {}
    for edge in typed:
        if not isinstance(edge, TaskDependency) or not isinstance(
            edge.policy, DependencyPolicy
        ):
            raise ValidationError("Invalid Blueprint dependency policy")
        name = blueprint_id(edge.task_id)
        if edge.policy == DependencyPolicy.ARTIFACT_READY:
            if not isinstance(edge.artifact_key, str) or not edge.artifact_key.strip():
                raise ValidationError(
                    f"artifact_ready dependency for {name} requires artifact_key"
                )
        elif edge.artifact_key is not None:
            raise ValidationError("Only artifact_ready edges may have an artifact_key")
        if name in overrides and edge != overrides[name]:
            raise ValidationError(f"conflicting dependency spec for task_id {name}")
        ids.setdefault(name)
        overrides[name] = edge
    return list(ids), [
        overrides.get(name) or TaskDependency(task_id=name) for name in ids
    ]
