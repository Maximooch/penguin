"""Validate operator edits against a task's current version and project graph."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from penguin.project.exceptions import TaskNotFoundError, ValidationError
from penguin.project.models import (
    ArtifactEvidence,
    DependencyPolicy,
    TaskDependency,
    TaskPhase,
    TaskStatus,
)
from penguin.project.verification import AcceptancePlan

if TYPE_CHECKING:
    from penguin.project.manager import ProjectManager
    from penguin.project.models import Task

__all__ = ["TaskChanges", "edit_task", "readiness"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Dependency(_Input):
    task_id: str = Field(min_length=1, max_length=256)
    policy: DependencyPolicy = DependencyPolicy.COMPLETION_REQUIRED
    artifact_key: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def _check_key(self) -> _Dependency:
        if bool(self.artifact_key) != (self.policy == DependencyPolicy.ARTIFACT_READY):
            raise ValueError("Only artifact_ready requires an artifact_key")
        return self


class _Evidence(_Input):
    key: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    path: str | None = None
    valid: StrictBool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class TaskChanges(_Input):
    """Batch definition fields, or request a single lifecycle or evidence edit."""

    status: Literal["active", "cancelled", "archived"] | None = None
    phase: Literal["pending", "blocked"] | None = None
    metadata: dict[str, Any] | None = Field(
        default=None, description="Merge annotations without modifying runtime fields."
    )
    dependency_specs: list[_Dependency] | None = Field(
        default=None, max_length=1000, description="Replace the complete upstream list."
    )
    recipe: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="A named recipe in the task's Blueprint. Set null to clear.",
    )
    artifact_evidence: _Evidence | None = None

    @model_validator(mode="after")
    def _one_operation(self) -> TaskChanges:
        fields = self.model_fields_set
        if not fields or any(getattr(self, key) is None for key in fields - {"recipe"}):
            raise ValueError("Provide at least one edit. Only recipe may be null.")
        if fields & {"status", "phase", "artifact_evidence"} and len(fields) > 1:
            raise ValueError("Submit status, phase or artifact evidence separately")
        return self


def readiness(manager: ProjectManager, task: Task, occupied: set[str]) -> str:
    """Use the scheduler's eligibility and dependency policies, including claims."""
    if task.status != TaskStatus.ACTIVE or task.id in occupied:
        return "not_ready"
    if manager._is_task_blocked(task):
        return "blocked"
    return "ready" if manager.can_schedule(task) else "not_ready"


def _lifecycle(
    manager: ProjectManager, task: Task, change: TaskChanges, *, preview: bool
) -> Task:
    reason = "Operator task update"
    if change.status:
        status = TaskStatus(change.status)
        manager.validate_status_transition(task, status)
        if preview:
            if not task.transition_to(status, reason, "operator"):
                raise ValidationError("Invalid task status")
            return task
        applied = manager.update_task_status(
            task.id, status, reason, "operator", expected_updated_at=task.updated_at
        )
    else:
        phase = TaskPhase(change.phase)
        manager.validate_phase_transition(task, phase)
        if preview:
            if task.phase != phase:
                task.set_phase(phase, reason)
            return task
        applied = manager.update_task_phase(
            task.id, phase, reason, expected_updated_at=task.updated_at
        )
    current = manager.get_task(task.id)
    if not applied or current is None:
        raise ValidationError("Task changed before the update")
    return current


def _definition(manager: ProjectManager, task: Task, change: TaskChanges) -> None:
    if change.metadata is not None:
        previous = task.metadata.get("annotations", {})
        if not isinstance(previous, dict):
            raise ValidationError("Existing annotations are not an object")
        annotations = {**previous, **change.metadata}
        try:
            encoded = json.dumps(annotations, allow_nan=False)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValidationError("Expected JSON annotations") from exc
        if len(encoded) > 16_384:
            raise ValidationError("Task annotations exceed 16 KiB")
        task.metadata["annotations"] = json.loads(encoded)
    if change.dependency_specs is not None:
        ids = [edge.task_id for edge in change.dependency_specs]
        if len(set(ids)) != len(ids):
            raise ValidationError("Duplicate dependency")
        task.dependencies = ids
        task.dependency_specs = [
            TaskDependency(**edge.model_dump()) for edge in change.dependency_specs
        ]
    if "recipe" in change.model_fields_set:
        task.recipe = change.recipe
        if task.recipe:
            manager._resolve_recipe_for(task)
        AcceptancePlan.for_task(task)


def edit_task(
    manager: ProjectManager,
    task_id: str,
    changes: dict[str, Any],
    *,
    expected_updated_at: str | None,
    dry_run: bool,
) -> Task:
    """Mutations require the exact generation reviewed by the caller."""
    if type(dry_run) is not bool or (not dry_run and not expected_updated_at):
        raise ValidationError("Apply requires dry_run=false and expected_updated_at")
    change = TaskChanges.model_validate(changes)
    task = manager.get_task(task_id)
    if task is None:
        raise TaskNotFoundError("Task not found", task_id)
    version = task.updated_at
    if expected_updated_at is not None and expected_updated_at != version:
        raise ValidationError("Task changed. Read it again before editing.")
    if (
        task.status in {TaskStatus.RUNNING, TaskStatus.PENDING_REVIEW}
        or task.id in manager.storage.one_shot_task_ids()
        or manager._waiting_for_answer(task)
    ):
        raise ValidationError("Resolve execution, clarification or review first")
    if change.status or change.phase:
        result = _lifecycle(manager, task, change, preview=dry_run)
        if dry_run:
            result.updated_at = version
        return result

    if not manager.can_schedule(task):
        raise ValidationError("Reopen and unblock the task before editing")
    evidence = change.artifact_evidence
    if evidence is not None:
        # Let ProjectManager assign the producer and verify paths and contents.
        task = manager.record_artifact(
            task.id,
            ArtifactEvidence(**evidence.model_dump()),
            expected_updated_at=version,
            dry_run=True,
        )
    else:
        _definition(manager, task, change)
    if not dry_run:
        task.updated_at = datetime.now(timezone.utc).isoformat()
    manager.storage.write_task_definition(
        task,
        expected_updated_at=version,
        validate_graph=(
            manager._check_dependency_cycles
            if change.dependency_specs is not None
            else None
        ),
        evidence_only=evidence is not None,
        preview=dry_run,
    )
    if not dry_run:
        if evidence is not None:
            manager._publish_event(
                "task_artifact_recorded",
                {"task_id": task.id, "key": evidence.key, "valid": evidence.valid},
            )
        else:
            manager._publish_event(
                "task_updated",
                {"task_id": task.id, "fields": sorted(change.model_fields_set)},
            )
    return task
