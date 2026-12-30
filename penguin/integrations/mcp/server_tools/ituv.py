"""ITUV orchestration tools for Penguin's MCP server surface."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from penguin.integrations.mcp.server_tools.base import MCPServerTool
from penguin.project.exceptions import (
    StateTransitionError,
    TaskNotFoundError,
    ValidationError,
)
from penguin.project.models import (
    ArtifactEvidence,
    DependencyPolicy,
    TaskPhase,
    TaskStatus,
)
from penguin.system.execution_context import get_current_execution_context
from penguin.web.services.project_payloads import (
    serialize_project_payload,
    serialize_task_payload,
)

__all__ = ["build_ituv_tools"]


def build_ituv_tools(core: Any) -> list[MCPServerTool]:
    """Build ITUV status/frontier/mutation tools for a Penguin core."""
    project_manager = getattr(core, "project_manager", None)
    if project_manager is None:
        return []

    # A caller-supplied user_id is never a worker credential. Keep claims scoped
    # to this server and the local execution identity across multiple calls.
    server_id = uuid.uuid4().hex

    def worker() -> str:
        context = get_current_execution_context()
        scope = (
            (context.session_id, context.agent_id, context.workspace_root)
            if context
            else None
        )
        digest = hashlib.sha256(f"{server_id}:{scope!r}".encode()).hexdigest()
        return f"mcp-{digest}"

    def claim_for(task: Any) -> str | None:
        if (
            task.status == TaskStatus.RUNNING
            and task.transition_history
            and task.transition_history[-1].user_id
        ):
            return worker()
        return None

    def capabilities(_arguments: dict[str, Any]) -> dict[str, Any]:
        return _capabilities_payload()

    def status(arguments: dict[str, Any]) -> dict[str, Any]:
        project_id = _optional_str(arguments.get("project_id"))
        task_id = _optional_str(arguments.get("task_id"))
        include_tasks = _optional_bool(arguments.get("include_tasks"), False)
        include_ready = _optional_bool(arguments.get("include_ready"), True)
        include_blocked = _optional_bool(arguments.get("include_blocked"), True)

        if not project_id and not task_id:
            return {
                "error": "missing_scope",
                "message": "project_id or task_id is required.",
            }

        project = None
        task = None
        if task_id:
            task = project_manager.get_task(task_id)
            if task is None:
                return {"error": "task_not_found", "task_id": task_id}
            if project_id and project_id != task.project_id:
                return {"error": "task_not_found", "task_id": task_id}
            project_id = project_id or getattr(task, "project_id", None)
        if project_id:
            project = project_manager.get_project(project_id)
            if project is None:
                return {"error": "project_not_found", "project_id": project_id}

        payload: dict[str, Any] = {
            "scope": {"project_id": project_id, "task_id": task_id},
            "capabilities": _capabilities_payload(),
        }
        if project is not None:
            project_tasks = project_manager.list_tasks(project_id=project.id)
            payload["project"] = serialize_project_payload(
                project,
                tasks=project_tasks if include_tasks else None,
            )
            payload["dag"] = _safe_project_dag_stats(project_manager, project.id)
            if include_ready:
                payload["ready_tasks"] = [
                    serialize_task_payload(item)
                    for item in project_manager.get_ready_tasks(project.id)
                ]
            if include_blocked:
                payload["blocked_ready_candidates"] = (
                    project_manager.get_blocked_ready_candidates(project.id)
                )
        if task is not None:
            payload["task"] = serialize_task_payload(task)
            payload["task_readiness"] = _task_readiness(project_manager, task)
        return payload

    def frontier(arguments: dict[str, Any]) -> dict[str, Any]:
        project_id = _required_str(arguments, "project_id")
        project = project_manager.get_project(project_id)
        if project is None:
            return {"error": "project_not_found", "project_id": project_id}
        limit = _optional_int(arguments.get("limit"), default=10) or 10
        include_blocked = _optional_bool(arguments.get("include_blocked"), True)
        ready_tasks = project_manager.get_ready_tasks(project_id)
        next_task = project_manager.get_next_task_dag(project_id)
        payload: dict[str, Any] = {
            "project": serialize_project_payload(project),
            "ready_count": len(ready_tasks),
            "ready_tasks": [
                serialize_task_payload(task) for task in ready_tasks[:limit]
            ],
            "next_task": serialize_task_payload(next_task) if next_task else None,
            "dag": _safe_project_dag_stats(project_manager, project_id),
        }
        if include_blocked:
            payload["blocked_ready_candidates"] = (
                project_manager.get_blocked_ready_candidates(project_id)
            )
        return payload

    def scoped_task(arguments: dict[str, Any]) -> Any:
        task = project_manager.get_task(_required_str(arguments, "task_id"))
        project_id = _optional_str(arguments.get("project_id"))
        return (
            task if task and (not project_id or task.project_id == project_id) else None
        )

    def signal(arguments: dict[str, Any]) -> dict[str, Any]:
        task_id = _required_str(arguments, "task_id")
        action = (_optional_str(arguments.get("action")) or "").lower()
        dry_run = arguments.get("dry_run") is not False
        reason = _optional_str(arguments.get("reason")) or "MCP ITUV signal"
        task = scoped_task(arguments)
        if task is None:
            return {"error": "task_not_found", "task_id": task_id}

        before = serialize_task_payload(task)
        claim_id = claim_for(task)
        try:
            if action == "set_status":
                status = _parse_status(_required_str(arguments, "status"))
                if status == TaskStatus.COMPLETED:
                    raise ValidationError(
                        "Approval requires the local review command or API"
                    )
                if status == TaskStatus.PENDING_REVIEW:
                    raise ValidationError("Use penguin_ituv_mark_ready_for_review")
                project_manager.validate_status_transition(
                    task, status, claim_id=claim_id
                )
                if dry_run:
                    changes = {"status": status.value}
                    if status == TaskStatus.RUNNING:
                        changes["phase"] = TaskPhase.IMPLEMENT.value
                    elif status == TaskStatus.ACTIVE:
                        changes["phase"] = TaskPhase.PENDING.value
                    return _dry_run_payload(task_id, action, before, changes)
                applied = project_manager.update_task_status(
                    task_id,
                    status,
                    reason=reason,
                    user_id=worker(),
                    claim_id=claim_id,
                    expected_updated_at=task.updated_at,
                )
            elif action in {"set_phase", "block", "unblock"}:
                if action == "block":
                    phase = TaskPhase.BLOCKED
                elif action == "unblock":
                    if task.phase != TaskPhase.BLOCKED:
                        raise ValidationError("Task is not currently in blocked phase")
                    phase = (
                        TaskPhase.IMPLEMENT
                        if task.status == TaskStatus.RUNNING
                        else TaskPhase.PENDING
                    )
                else:
                    phase = _parse_phase(_required_str(arguments, "phase"))
                project_manager.validate_phase_transition(
                    task, phase, claim_id=claim_id
                )
                if dry_run:
                    changes = {"phase": phase.value}
                    if (
                        phase == TaskPhase.IMPLEMENT
                        and task.status == TaskStatus.ACTIVE
                    ):
                        changes["status"] = TaskStatus.RUNNING.value
                    return _dry_run_payload(task_id, action, before, changes)
                applied = project_manager.update_task_phase(
                    task_id,
                    phase,
                    reason=reason,
                    claim_id=claim_id,
                    owner=worker(),
                    expected_updated_at=task.updated_at,
                )
            else:
                return {
                    "error": "unsupported_action",
                    "supported_actions": [
                        "set_status",
                        "set_phase",
                        "block",
                        "unblock",
                    ],
                }
            if not applied:
                raise ValidationError("Task changed or is unavailable")
        except (
            ValueError,
            StateTransitionError,
            ValidationError,
            TaskNotFoundError,
        ) as exc:
            return _mutation_rejected(
                task_id=task_id, action=action, reason=str(exc), before=before
            )
        updated = project_manager.get_task(task_id)
        return {
            "status": "applied",
            "task_id": task_id,
            "action": action,
            "dry_run": False,
            "before": before,
            "after": serialize_task_payload(updated) if updated else None,
        }

    def mark_ready_for_review(arguments: dict[str, Any]) -> dict[str, Any]:
        task_id = _required_str(arguments, "task_id")
        dry_run = arguments.get("dry_run") is not False
        task = scoped_task(arguments)
        if task is None:
            return {"error": "task_not_found", "task_id": task_id}
        before = serialize_task_payload(task)
        try:
            updated = project_manager.mark_task_execution_ready_for_review(
                task_id=task.id,
                executor_id=_optional_str(arguments.get("executor_id")) or "mcp",
                response=_optional_str(arguments.get("response"))
                or "Marked ready by MCP ITUV tool.",
                task_prompt=_optional_str(arguments.get("task_prompt")),
                context=_optional_dict(arguments.get("context")),
                claim_id=claim_for(task),
                expected_updated_at=task.updated_at,
                dry_run=dry_run,
            )
        except (StateTransitionError, ValidationError, TaskNotFoundError) as exc:
            return _mutation_rejected(
                task_id=task.id,
                action="mark_ready_for_review",
                reason=str(exc),
                before=before,
            )
        if dry_run:
            return _dry_run_payload(
                task.id,
                "mark_ready_for_review",
                before,
                {"status": updated.status.value, "phase": updated.phase.value},
            )
        return {
            "status": "applied",
            "task_id": task.id,
            "action": "mark_ready_for_review",
            "dry_run": False,
            "before": before,
            "after": serialize_task_payload(updated),
        }

    def record_artifact(arguments: dict[str, Any]) -> dict[str, Any]:
        task_id = _required_str(arguments, "task_id")
        dry_run = arguments.get("dry_run") is not False
        task = scoped_task(arguments)
        if task is None:
            return {"error": "task_not_found", "task_id": task_id}
        before = serialize_task_payload(task)
        try:
            artifact = ArtifactEvidence(
                key=_required_str(arguments, "key"),
                kind=_required_str(arguments, "kind"),
                path=arguments.get("path"),
                producer_task_id=arguments.get("producer_task_id"),
                created_at=arguments.get("created_at"),
                valid=False if arguments.get("valid") is None else arguments["valid"],
                metadata={}
                if arguments.get("metadata") is None
                else arguments["metadata"],
            )
            updated = project_manager.record_artifact(
                task.id,
                artifact,
                claim_id=claim_for(task),
                expected_updated_at=task.updated_at,
                dry_run=dry_run,
            )
        except (
            ValueError,
            StateTransitionError,
            ValidationError,
            TaskNotFoundError,
        ) as exc:
            return _mutation_rejected(
                task_id=task.id,
                action="record_artifact",
                reason=str(exc),
                before=before,
            )
        return {
            "status": "dry_run" if dry_run else "applied",
            "task_id": task.id,
            "action": "record_artifact",
            "dry_run": dry_run,
            "artifact": updated.artifact_evidence[-1].to_dict(),
            "before" if dry_run else "after": before
            if dry_run
            else serialize_task_payload(updated),
        }

    return [
        MCPServerTool(
            name="penguin_ituv_capabilities",
            description=(
                "Report Penguin ITUV lifecycle/status semantics and read-only MCP "
                "orchestration capabilities."
            ),
            input_schema=_schema({}),
            handler=capabilities,
        ),
        MCPServerTool(
            name="penguin_ituv_status",
            description=(
                "Return read-only ITUV/project/task lifecycle truth, including "
                "status, phase, dependencies, artifact evidence, and DAG readiness."
            ),
            input_schema=_schema(
                {
                    "project_id": {"type": "string"},
                    "task_id": {"type": "string"},
                    "include_tasks": {"type": "boolean"},
                    "include_ready": {"type": "boolean"},
                    "include_blocked": {"type": "boolean"},
                }
            ),
            handler=status,
        ),
        MCPServerTool(
            name="penguin_ituv_signal",
            description=(
                "Dry-run or apply validated ITUV task status/phase signals. "
                "Defaults to dry_run=true."
            ),
            input_schema=_schema(
                {
                    "task_id": {"type": "string"},
                    "project_id": {"type": "string"},
                    "action": {"type": "string"},
                    "status": {"type": "string"},
                    "phase": {"type": "string"},
                    "reason": {"type": "string"},
                    "user_id": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                },
                required=["task_id", "action"],
            ),
            handler=signal,
        ),
        MCPServerTool(
            name="penguin_ituv_mark_ready_for_review",
            description=(
                "Dry-run or mark a successful task execution as phase=done and "
                "status=pending_review through ProjectManager semantics."
            ),
            input_schema=_schema(
                {
                    "task_id": {"type": "string"},
                    "project_id": {"type": "string"},
                    "executor_id": {"type": "string"},
                    "response": {"type": "string"},
                    "task_prompt": {"type": "string"},
                    "context": {"type": "object"},
                    "dry_run": {"type": "boolean"},
                },
                required=["task_id"],
            ),
            handler=mark_ready_for_review,
        ),
        MCPServerTool(
            name="penguin_ituv_record_artifact",
            description=(
                "Dry-run or attach machine-checkable artifact evidence to a task. "
                "Defaults to dry_run=true."
            ),
            input_schema=_schema(
                {
                    "task_id": {"type": "string"},
                    "project_id": {"type": "string"},
                    "key": {"type": "string"},
                    "kind": {"type": "string"},
                    "path": {"type": "string"},
                    "producer_task_id": {"type": "string"},
                    "created_at": {"type": "string"},
                    "valid": {"type": "boolean"},
                    "metadata": {"type": "object"},
                    "dry_run": {"type": "boolean"},
                },
                required=["task_id", "key", "kind"],
            ),
            handler=record_artifact,
        ),
        MCPServerTool(
            name="penguin_ituv_frontier",
            description=(
                "Return the current dependency-aware DAG frontier for a project "
                "without starting or mutating execution."
            ),
            input_schema=_schema(
                {
                    "project_id": {"type": "string"},
                    "limit": {"type": "integer"},
                    "include_blocked": {"type": "boolean"},
                },
                required=["project_id"],
            ),
            handler=frontier,
        ),
    ]


def _capabilities_payload() -> dict[str, Any]:
    transitions = {
        status.value: [target.value for target in targets]
        for status, targets in TaskStatus.valid_transitions().items()
    }
    return {
        "slice": "4B",
        "read_only": False,
        "mutation_tools_exposed": True,
        "tools": [
            "penguin_ituv_capabilities",
            "penguin_ituv_status",
            "penguin_ituv_frontier",
            "penguin_ituv_signal",
            "penguin_ituv_mark_ready_for_review",
            "penguin_ituv_record_artifact",
        ],
        "phases": [phase.value for phase in TaskPhase],
        "statuses": [status.value for status in TaskStatus],
        "status_transitions": transitions,
        "phase_transitions": {
            phase.value: [target.value for target in targets]
            for phase, targets in TaskPhase.allowed_transitions().items()
        },
        "dependency_policies": [policy.value for policy in DependencyPolicy],
        "dependency_readiness_rules": {
            "completion_required": "Unlocks only when upstream status is completed.",
            "review_ready_ok": (
                "Unlocks when upstream phase is done and status is pending_review "
                "or completed."
            ),
            "artifact_ready": (
                "Unlocks when valid matching artifact evidence exists on the "
                "upstream dependency task."
            ),
        },
        "known_gaps": [
            "Mutations default to dry_run=true. Set dry_run=false to apply.",
            "Task-specific readiness uses current ProjectManager dependency semantics.",
            "Approval requires the local review command or API.",
        ],
    }


def _safe_project_dag_stats(project_manager: Any, project_id: str) -> dict[str, Any]:
    try:
        return project_manager.get_dag_stats(project_id)
    except Exception as exc:
        return {"error": "dag_stats_failed", "message": str(exc)}


def _task_readiness(project_manager: Any, task: Any) -> dict[str, Any]:
    blockers = []
    try:
        tasks = project_manager.list_tasks(project_id=task.project_id)
        task_map = {item.id: item for item in tasks}
        blockers = project_manager.get_unsatisfied_dependencies(task, task_map)
    except Exception as exc:  # pragma: no cover - defensive read-only boundary
        return {
            "ready_for_runmode": False,
            "error": "readiness_failed",
            "message": str(exc),
        }
    return {
        "ready_for_runmode": project_manager.can_schedule(task) and not blockers,
        "blocked": bool(blockers)
        or task.phase == TaskPhase.BLOCKED
        or (
            task.status == TaskStatus.ACTIVE and not project_manager.can_schedule(task)
        ),
        "blockers": blockers,
        "status": task.status.value,
        "phase": task.phase.value,
    }


def _parse_status(value: str) -> TaskStatus:
    try:
        return TaskStatus(value)
    except ValueError as exc:
        valid = ", ".join(status.value for status in TaskStatus)
        raise ValueError(f"Invalid status '{value}'. Valid statuses: {valid}") from exc


def _parse_phase(value: str) -> TaskPhase:
    try:
        return TaskPhase(value)
    except ValueError as exc:
        valid = ", ".join(phase.value for phase in TaskPhase)
        raise ValueError(f"Invalid phase '{value}'. Valid phases: {valid}") from exc


def _mutation_rejected(
    *, task_id: str, action: str, reason: str, before: dict[str, Any]
) -> dict[str, Any]:
    return {
        "status": "rejected",
        "task_id": task_id,
        "action": action,
        "reason": reason,
        "before": before,
    }


def _dry_run_payload(
    task_id: str, action: str, before: dict[str, Any], would_apply: dict[str, Any]
) -> dict[str, Any]:
    return {
        "status": "dry_run",
        "task_id": task_id,
        "action": action,
        "dry_run": True,
        "before": before,
        "would_apply": would_apply,
    }


def _optional_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _schema(
    properties: dict[str, dict[str, Any]], *, required: list[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _required_str(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} is required")
    return value.strip()


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return str(value)


def _optional_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _optional_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    return int(value)


__all__ = ["build_ituv_tools"]
