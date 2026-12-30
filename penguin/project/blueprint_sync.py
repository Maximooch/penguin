"""Resolve every Blueprint edge before publishing a complete task graph."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .blueprint_edges import blueprint_id, merge_edges
from .exceptions import DependencyError, ProjectNotFoundError, ValidationError
from .markdown import save_import
from .models import Blueprint, Project, Task
from .phase_limits import PHASE_LIMITS_KEY, validate_phase_limits
from .verification import AcceptancePlan

if TYPE_CHECKING:
    from .manager import ProjectManager

__all__ = ["sync_blueprint"]


def _new_project(manager: ProjectManager, blueprint: Blueprint) -> Project:
    title = blueprint.title
    if not isinstance(title, str) or not title.strip():
        raise ValidationError("Project name cannot be empty")
    project_id = manager._generate_id(title)
    now = datetime.utcnow().isoformat()
    return Project(
        id=project_id,
        name=title.strip(),
        description=blueprint.overview or f"Project from Blueprint: {title}",
        tags=blueprint.labels,
        created_at=now,
        updated_at=now,
        workspace_path=manager.artifact_root / "projects" / project_id,
    )


def _changed(prior: Task, task: Task) -> bool:
    """A repeated sync leaves task versions and active claims alone."""
    return any(
        getattr(prior, name) != getattr(task, name)
        for name in (
            "title",
            "description",
            "priority",
            "tags",
            "due_date",
            "recipe",
            "acceptance_criteria",
            "metadata",
            "dependencies",
            "dependency_specs",
        )
    )


def _check_edit(manager: ProjectManager, prior: Task, task: Task) -> None:
    if manager.can_schedule(prior):
        return
    if prior.metadata.get(PHASE_LIMITS_KEY) != task.metadata.get(PHASE_LIMITS_KEY):
        raise ValidationError(
            "Cannot change timeboxes while a task is running or reviewed"
        )
    if (
        prior.metadata.get("acceptance_checks")
        or task.metadata.get("acceptance_checks")
    ) and AcceptancePlan.for_task(prior) != AcceptancePlan.for_task(task):
        raise ValidationError("Reopen the task before changing verified criteria")
    raise ValidationError("Cannot change an owned or reviewed Blueprint task")


@dataclass
class _Import:
    manager: ProjectManager
    blueprint: Blueprint
    project_id: str
    create_missing: bool
    update_existing: bool
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def prepare(self, existing: list[Task]) -> tuple[list[Task], list[Task]]:
        previous: dict[str, Task] = {}
        for task in existing:
            if task.project_id != self.project_id:
                raise ValidationError("Task belongs to a different project")
            if task.blueprint_id:
                if task.blueprint_id in previous:
                    raise ValidationError("Ambiguous saved Blueprint ID")
                previous[task.blueprint_id] = task

        seen = set()
        selected: dict[str, Task] = {}
        identifiers = {key: task.id for key, task in previous.items()}
        for item in self.blueprint.items:
            name = blueprint_id(item.id)
            if name in seen:
                raise ValidationError(f"Duplicate Blueprint task ID {name}")
            seen.add(name)
            if not isinstance(item.title, str) or not item.title.strip():
                raise ValidationError(f"Expected a title for {name}")
            if item.acceptance_checks:
                AcceptancePlan.parse(
                    item.acceptance_criteria, item.acceptance_checks, item.recipe
                )
            prior = previous.get(name)
            if prior and self.update_existing:
                task = deepcopy(prior)
                self.manager._update_task_from_blueprint_item(
                    task, item, self.blueprint
                )
            elif not prior and self.create_missing:
                task = self.manager._create_task_from_blueprint_item(
                    item, self.blueprint, self.project_id
                )
            else:
                self.skipped.append(name)
                continue
            selected[name] = task
            identifiers[name] = task.id

        graph = {task.id: task.dependencies for task in existing}
        for item in self.blueprint.items:
            if item.id not in selected:
                continue
            task = selected[item.id]
            _, edges = merge_edges(item.depends_on, item.dependency_specs)
            resolved = []
            for edge in edges:
                if edge.task_id not in identifiers:
                    raise DependencyError(
                        f"Task {item.id} depends on missing task {edge.task_id}"
                    )
                resolved.append(replace(edge, task_id=identifiers[edge.task_id]))
            task.dependency_specs = resolved
            task.dependencies = [edge.task_id for edge in resolved]
            graph[task.id] = task.dependencies
            prior = previous.get(item.id)
            if prior is None:
                self.created.append(item.id)
            elif _changed(prior, task):
                _check_edit(self.manager, prior, task)
                self.updated.append(item.id)
            else:
                self.skipped.append(item.id)
        self.manager._check_dependency_cycles(graph)
        return (
            [selected[name] for name in self.created],
            [selected[name] for name in self.updated],
        )


def sync_blueprint(
    manager: ProjectManager,
    blueprint: Blueprint,
    project_id: str | None,
    *,
    create_missing: bool,
    update_existing: bool,
) -> dict[str, Any]:
    """Create or update a project in one transaction, then notify observers."""
    validate_phase_limits(blueprint.phase_timebox_sec)
    if project_id is None:
        project = _new_project(manager, blueprint)
    else:
        project = manager.get_project(project_id)
        if not project:
            raise ProjectNotFoundError(f"Project '{project_id}' not found", project_id)
    batch = _Import(manager, blueprint, project.id, create_missing, update_existing)
    if project_id is None:
        created, _ = batch.prepare([])
        save_import(manager.storage, project, created)
        manager._publish_event(
            "project_created", {"project_id": project.id, "project_name": project.name}
        )
    else:
        manager.storage.sync_blueprint_tasks(project.id, batch.prepare)
    result = {
        "project_id": project.id,
        "blueprint_title": blueprint.title,
        "created": batch.created,
        "updated": batch.updated,
        "skipped": batch.skipped,
        "total_items": len(blueprint.items),
    }
    manager._publish_event("blueprint_synced", result)
    return result
