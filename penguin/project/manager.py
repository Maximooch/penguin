"""ProjectManager - Main interface for the Project and Task Management System.

This module provides a comprehensive project and task management interface with
both synchronous and asynchronous APIs, event integration, and advanced features
like dependency tracking, DAG-based scheduling, and resource management.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

from penguin.runtime import Runs
from penguin.runtime.attempts import claim_attempt
from penguin.runtime.automations import Automations
from penguin.runtime.time_limits import validate_minutes

if TYPE_CHECKING:
    import networkx as nx


def _nx():
    import networkx as nx

    return nx

from .artifacts import artifact_ready, prepare_artifact
from .clarification_policy import blueprint_wait_policy, wait_seconds
from .markdown import initial_tasks, save_import
from .phase_limits import PHASE_LIMITS_KEY, validate_phase_limits
from .models import (
    ArtifactEvidence,
    Blueprint,
    BlueprintItem,
    DependencyPolicy,
    ExecutionResult,
    Project,
    Task,
    TaskDependency,
    TaskPhase,
    TaskStatus,
)
from .storage import ProjectStorage
from .verification import AcceptancePlan
from .runtime_jobs import RuntimeJobRecord
from .exceptions import (
    ProjectError, ValidationError, ProjectNotFoundError, 
    TaskNotFoundError, StateTransitionError, DependencyError
)

logger = logging.getLogger(__name__)


class ProjectManager:
    """Main interface for project and task management.
    
    Features:
    - Dual sync/async API for maximum flexibility
    - SQLite-backed persistent storage with ACID transactions
    - Event-driven updates with EventBus integration
    - Dependency tracking and validation
    - Resource constraint management
    - Execution tracking and metrics
    """
    
    def __init__(self, workspace_path: Union[str, Path]):
        """Initialize ProjectManager with workspace path.
        
        Args:
            workspace_path: Root directory for projects and database
        """
        self.workspace_path = Path(workspace_path)
        self.workspace_path.mkdir(parents=True, exist_ok=True)
        
        # Initialize storage
        db_path = self.workspace_path / "projects.db"
        self.storage = ProjectStorage(db_path)
        self.artifact_root = self.storage.artifact_root
        self.runs = Runs(self.storage)
        self.automations = Automations(self.storage)
        
        # Event system integration
        self._event_bus = None
        try:
            from penguin.utils.events import EventBus
            self._event_bus = EventBus.get_instance()
            logger.info("EventBus integration enabled")
        except ImportError:
            logger.warning("EventBus not available - events will be disabled")
        
        # Default tie-breaker order for DAG frontier selection
        self._tie_breakers: List[str] = [
            "priority_desc",
            "due_date_asc",
            "sequence",
            "effort_asc",
            "value_desc",
            "risk_asc",
            "created_at_asc",
        ]
        
        logger.info(f"ProjectManager initialized with workspace: {workspace_path}")
    
    # ==================== Runtime Job Operations ====================

    def upsert_runtime_job(self, record: RuntimeJobRecord) -> None:
        """Create or update a durable runtime job record."""
        self.storage.upsert_runtime_job(record)

    def get_runtime_job(self, job_id: str) -> Optional[RuntimeJobRecord]:
        """Return a durable runtime job record by ID."""
        return self.storage.get_runtime_job(job_id)

    def list_runtime_jobs(
        self,
        *,
        status: Optional[str] = None,
        project_id: Optional[str] = None,
        task_id: Optional[str] = None,
        limit: Optional[int] = 50,
    ) -> List[RuntimeJobRecord]:
        """List durable runtime job records with optional filters."""
        return self.storage.list_runtime_jobs(
            status=status,
            project_id=project_id,
            task_id=task_id,
            limit=limit,
        )

    # ==================== Project Operations ====================
    
    def create_project(
        self,
        name: str,
        description: str,
        tags: Optional[List[str]] = None,
        budget_tokens: Optional[int] = None,
        budget_minutes: Optional[int] = None,
        workspace_path: Optional[Union[str, Path]] = None,
        initial_task_titles: list[str] | None = None,
        **metadata
    ) -> Project:
        """Create a new project.
        
        Args:
            name: Project name (must be unique)
            description: Project description
            tags: Optional list of tags for categorization
            budget_tokens: Optional token budget limit
            budget_minutes: Optional time budget in minutes
            initial_task_titles: Independent Markdown tasks to insert atomically
            **metadata: Additional project metadata
            
        Returns:
            Created Project instance
            
        Raises:
            ValidationError: If name is invalid or already exists
        """
        validate_minutes(budget_minutes)
        if not name or not name.strip():
            raise ValidationError("Project name cannot be empty", field="name")
        
        # Check for existing project with same name
        existing = self.storage.get_project_by_name(name.strip())
        if existing:
            raise ValidationError(f"Project '{name}' already exists", field="name")
        
        # Create project
        now = datetime.utcnow().isoformat()
        project_id = self._generate_id(name)
        
        # Set up workspace paths
        if initial_task_titles is not None:
            if workspace_path is not None:
                raise ValidationError("Markdown imports allocate their own project directory")
            workspace_path = self.artifact_root / "projects" / project_id
        elif workspace_path is not None:
            explicit_workspace_path = Path(workspace_path).expanduser().resolve()
            workspace_path = explicit_workspace_path
        else:
            workspace_path = self.workspace_path / "projects" / project_id
        context_path = workspace_path / "context"
        
        project = Project(
            id=project_id,
            name=name.strip(),
            description=description,
            created_at=now,
            updated_at=now,
            workspace_path=workspace_path,
            context_path=context_path,
            tags=tags or [],
            metadata=metadata,
            budget_tokens=budget_tokens,
            budget_minutes=budget_minutes
        )
        
        tasks = (
            initial_tasks(project, initial_task_titles, self._generate_id)
            if initial_task_titles is not None else []
        )
        if tasks:
            save_import(self.storage, project, tasks)
        else:
            workspace_path.mkdir(parents=True, exist_ok=True)
            context_path.mkdir(parents=True, exist_ok=True)
            self.storage.create_project(project)
        
        # Publish event
        self._publish_event("project_created", {
            "project_id": project.id,
            "project_name": project.name
        })
        for task in tasks:
            self._publish_event("task_created", {
                "project_id": project.id, "task_id": task.id, "task_title": task.title,
            })
        
        logger.info(f"Created project: {name} ({project.id})")
        return project
    
    async def create_project_async(
        self,
        name: str,
        description: str,
        tags: Optional[List[str]] = None,
        budget_tokens: Optional[int] = None,
        budget_minutes: Optional[int] = None,
        workspace_path: Optional[Union[str, Path]] = None,
        **metadata
    ) -> Project:
        """Async version of create_project."""
        def _create_project():
            return self.create_project(
                name=name,
                description=description,
                tags=tags,
                budget_tokens=budget_tokens,
                budget_minutes=budget_minutes,
                workspace_path=workspace_path,
                **metadata
            )
        return await asyncio.get_event_loop().run_in_executor(None, _create_project)
    
    def get_project(self, project_id: str) -> Optional[Project]:
        """Get a project by ID."""
        return self.storage.get_project(project_id)
    
    async def get_project_async(self, project_id: str) -> Optional[Project]:
        """Async version of get_project."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.get_project, project_id
        )
    
    def get_project_by_name(self, name: str) -> Optional[Project]:
        """Get a project by name."""
        return self.storage.get_project_by_name(name)
    
    def list_projects(self, status: Optional[str] = None) -> List[Project]:
        """List all projects, optionally filtered by status."""
        return self.storage.list_projects(status)
    
    async def list_projects_async(self, status: Optional[str] = None) -> List[Project]:
        """Async version of list_projects."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.list_projects, status
        )
    
    # ==================== Task Operations ====================
    
    def create_task(
        self,
        title: str,
        description: str,
        project_id: Optional[str] = None,
        parent_task_id: Optional[str] = None,
        priority: int = 0,
        tags: Optional[List[str]] = None,
        dependencies: Optional[List[str]] = None,
        due_date: Optional[str] = None,
        budget_tokens: Optional[int] = None,
        budget_minutes: Optional[int] = None,
        allowed_tools: Optional[List[str]] = None,
        acceptance_criteria: Optional[List[str]] = None,
        recipe: Optional[str] = None,
        blueprint_source: Optional[str] = None,
        **metadata
    ) -> Task:
        """Create a new task.
        
        Args:
            title: Task title (must be unique within project)
            description: Detailed task description
            project_id: Optional parent project ID
            parent_task_id: Optional parent task for hierarchical tasks
            priority: Task priority (lower = higher priority)
            tags: Optional list of tags
            dependencies: Optional list of task IDs this task depends on
            due_date: Optional due date in ISO format
            budget_tokens: Optional token budget limit
            budget_minutes: Optional time budget in minutes
            allowed_tools: Optional list of allowed tools for execution
            acceptance_criteria: Optional list of acceptance criteria
            recipe: Optional recipe name from the task's Blueprint
            blueprint_source: Workspace-relative Blueprint path for usage checks
            **metadata: Additional task metadata
            
        Returns:
            Created Task instance
            
        Raises:
            ValidationError: If title is invalid or already exists
            ProjectNotFoundError: If project_id doesn't exist
            TaskNotFoundError: If parent_task_id doesn't exist
            DependencyError: If dependencies create cycles
        """
        validate_minutes(budget_minutes)
        if not title or not title.strip():
            raise ValidationError("Task title cannot be empty", field="title")
        
        # Validate project exists
        if project_id:
            project = self.storage.get_project(project_id)
            if not project:
                raise ProjectNotFoundError(f"Project '{project_id}' not found", project_id)
        
        # Validate parent task exists and is in same project
        if parent_task_id:
            parent_task = self.storage.get_task(parent_task_id)
            if not parent_task:
                raise TaskNotFoundError(f"Parent task '{parent_task_id}' not found", parent_task_id)
            if parent_task.project_id != project_id:
                raise ValidationError("Parent task must be in the same project", field="parent_task_id")
        
        # Check for existing task with same title in project
        existing = self.storage.get_task_by_title(title.strip(), project_id)
        if existing:
            scope = f"project '{project_id}'" if project_id else "independent tasks"
            raise ValidationError(f"Task '{title}' already exists in {scope}", field="title")
        
        # Create task identity early so dependency validation can reason
        # about the prospective graph, not just existing rows.
        now = datetime.utcnow().isoformat()
        task_id = self._generate_id(title)

        # Validate dependencies exist and don't create cycles
        if dependencies:
            self._validate_dependencies(dependencies, project_id, task_id=task_id)
        
        # Create task
        task = Task(
            id=task_id,
            title=title.strip(),
            description=description,
            status=TaskStatus.ACTIVE,
            created_at=now,
            updated_at=now,
            priority=priority,
            project_id=project_id,
            parent_task_id=parent_task_id,
            tags=tags or [],
            dependencies=dependencies or [],
            dependency_specs=[
                TaskDependency(
                    task_id=dep_id,
                    policy=DependencyPolicy.COMPLETION_REQUIRED,
                )
                for dep_id in (dependencies or [])
            ],
            due_date=due_date,
            metadata=metadata,
            budget_tokens=budget_tokens,
            budget_minutes=budget_minutes,
            allowed_tools=allowed_tools,
            acceptance_criteria=acceptance_criteria or [],
            recipe=recipe,
            blueprint_source=blueprint_source,
        )
        
        # Validate the waiting policy before creating an executable task.
        wait_seconds(task)
        if "acceptance_checks" in metadata:
            AcceptancePlan.for_task(task)
        self.storage.create_task(task)
        
        # Publish event
        self._publish_event("task_created", {
            "task_id": task.id,
            "task_title": task.title,
            "project_id": project_id
        })
        
        logger.info(f"Created task: {title} ({task.id})")
        return task
    
    async def create_task_async(
        self,
        title: str,
        description: str,
        project_id: Optional[str] = None,
        **kwargs
    ) -> Task:
        """Async version of create_task."""
        def _create_task():
            return self.create_task(
                title=title,
                description=description,
                project_id=project_id,
                **kwargs
            )
        return await asyncio.get_event_loop().run_in_executor(None, _create_task)
    
    def get_task(self, task_id: str) -> Optional[Task]:
        """Get a task by ID with full execution history."""
        return self.storage.get_task(task_id)
    
    async def get_task_async(self, task_id: str) -> Optional[Task]:
        """Async version of get_task."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.get_task, task_id
        )
    
    def get_task_by_title(self, title: str, project_id: Optional[str] = None) -> Optional[Task]:
        """Get a task by title, optionally within a specific project."""
        return self.storage.get_task_by_title(title, project_id)

    def claim_task(
        self,
        task_id: str,
        *,
        owner: str | None = None,
        reason: str | None = None,
        expected_updated_at: str | None = None,
    ) -> Task | None:
        """Acquire an eligible task once, even across independent schedulers."""
        claimed = self.storage.claim_task(
            task_id,
            owner=owner,
            reason=reason,
            ready=lambda task, dependencies: (
                (expected_updated_at is None or task.updated_at == expected_updated_at)
                and self.can_schedule(task)
                and not self._get_unsatisfied_dependencies(task, dependencies)
            ),
        )
        if claimed is not None:
            self._publish_status_change(claimed, TaskStatus.ACTIVE, reason)
        return claimed

    def _publish_status_change(
        self, task: Task, previous: TaskStatus, reason: str | None
    ) -> None:
        self._publish_event(
            "task_status_changed",
            {
                "task_id": task.id,
                "old_status": previous.value,
                "new_status": task.status.value,
                "reason": reason,
            },
        )

    @staticmethod
    def owns_task(task: Task, owner: str) -> bool:
        """Check the current claim, including after a task has been requeued."""
        return bool(
            task.status == TaskStatus.RUNNING
            and task.transition_history
            and task.transition_history[-1].to_state == TaskStatus.RUNNING
            and task.transition_history[-1].user_id == owner
        )

    @classmethod
    def _validate_owner(cls, task: Task, claim_id: str | None) -> None:
        """A missing worker ID never confers access to a named active claim."""
        if claim_id is not None:
            if cls.owns_task(task, claim_id):
                return
            raise StateTransitionError(
                "Task claim is no longer current",
                task.status.value, task.status.value, task.id,
            )
        elif (
            task.status != TaskStatus.RUNNING
            or not task.transition_history
            or not task.transition_history[-1].user_id
        ):
            return
        raise StateTransitionError(
            "Only the current task owner can modify this execution",
            task.status.value, task.status.value, task.id,
        )

    def release_task_claim(
        self,
        task_id: str,
        owner: str,
        *,
        failed: bool = False,
        reason: str | None = None,
        expected_resume_generation: int = 0,
    ) -> bool:
        """Settle exactly this worker's claim, without disturbing a newer run."""
        task = self.storage.get_task(task_id)
        if task is None or not self.owns_task(task, owner):
            return False
        if task.phase == TaskPhase.BLOCKED or self._waiting_for_answer(task):
            return False
        version = task.updated_at
        target = TaskStatus.FAILED if failed else TaskStatus.ACTIVE
        with self.storage._get_connection() as db:
            run = claim_attempt(db, self.storage, task.id)
        if run and run.claim_id == owner:
            if (
                run.status == "waiting_input"
                or run.resume_generation != expected_resume_generation
            ):
                return False
            if run.status in {"timed_out", "stale"}:
                target = TaskStatus.FAILED
            elif run.cancel_requested or run.status == "cancelled":
                target = TaskStatus.CANCELLED
        if not task.transition_to(target, reason, owner):
            return False
        if not self.storage.update_task(
            task, expected_status=TaskStatus.RUNNING, expected_updated_at=version
        ):
            return False
        self._publish_status_change(task, TaskStatus.RUNNING, reason)
        return True

    def validate_status_transition(
        self, task: Task, new_status: TaskStatus, *, claim_id: str | None = None
    ) -> None:
        """Check lifecycle, current owner and readiness before a status change."""
        self._validate_owner(task, claim_id)
        if (
            not task.can_transition_to(new_status)
            or new_status == TaskStatus.PENDING_REVIEW
            or (new_status == TaskStatus.RUNNING and self._is_task_blocked(task))
            or (
                new_status == TaskStatus.ACTIVE
                and (task.phase == TaskPhase.BLOCKED or self._waiting_for_answer(task))
            )
        ):
            raise StateTransitionError(
                f"Invalid status transition from {task.status.value} to {new_status.value}",
                task.status.value, new_status.value, task.id,
            )

    def update_task_status(
        self, 
        task_id: str, 
        new_status: TaskStatus, 
        reason: Optional[str] = None,
        user_id: Optional[str] = None,
        *,
        claim_id: str | None = None,
        expected_updated_at: str | None = None,
    ) -> bool:
        """Update a task's status with validation and event publishing.
        
        Args:
            task_id: ID of task to update
            new_status: New status to transition to
            reason: Optional reason for the transition
            user_id: Optional user ID making the change
            
        Returns:
            True if transition was successful
            
        Raises:
            TaskNotFoundError: If task doesn't exist
            StateTransitionError: If transition is invalid
        """
        task = self.storage.get_task(task_id)
        if not task:
            raise TaskNotFoundError(f"Task '{task_id}' not found", task_id)

        if expected_updated_at is not None and task.updated_at != expected_updated_at:
            return False
        if new_status == TaskStatus.COMPLETED and task.status == TaskStatus.PENDING_REVIEW:
            self.approve_task(
                task_id, reviewer=user_id or "operator", notes=reason,
                expected_updated_at=task.updated_at,
            )
            return True
        
        if new_status in {TaskStatus.PENDING_REVIEW, TaskStatus.COMPLETED} and task.phase != TaskPhase.DONE:
            raise StateTransitionError(
                f"Invalid status/phase combination: cannot set status {new_status.value} while phase is {task.phase.value}",
                task.status.value,
                new_status.value,
                task_id,
            )

        if new_status == TaskStatus.RUNNING:
            if task.status == TaskStatus.RUNNING:
                return False
            if task.status == TaskStatus.ACTIVE:
                return self.claim_task(
                    task_id, owner=user_id, reason=reason, expected_updated_at=task.updated_at
                ) is not None
        if new_status == TaskStatus.ACTIVE and (
            task.phase == TaskPhase.BLOCKED or self._waiting_for_answer(task)
        ):
            return False
        self.validate_status_transition(task, new_status, claim_id=claim_id)
        previous = task.status
        version = task.updated_at
        if not task.transition_to(new_status, reason, user_id):
            raise StateTransitionError(
                f"Invalid transition from {task.status.value} to {new_status.value}",
                task.status.value,
                new_status.value,
                task_id
            )
        
        if not self.storage.update_task(
            task, expected_status=previous, expected_updated_at=version
        ):
            return False
        self._publish_status_change(task, previous, reason)
        
        logger.info(f"Task {task_id} status changed to {new_status.value}")
        return True
    
    def approve_task(
        self,
        task_id: str,
        reviewer: str,
        notes: str | None = None,
        *,
        expected_updated_at: str | None = None,
    ) -> Task:
        """Approve the exact reviewed generation or reject a concurrent change."""
        task = self.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(f"Task '{task_id}' not found", task_id)
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValidationError("An approval requires a reviewer")
        if task.status == TaskStatus.COMPLETED:
            return task
        if task.status != TaskStatus.PENDING_REVIEW or task.phase != TaskPhase.DONE:
            raise StateTransitionError(
                "Task must be pending_review before it can be approved",
                task.status.value, TaskStatus.COMPLETED.value, task.id,
            )
        version = task.updated_at
        task.approve(reviewer, notes)
        if (
            (expected_updated_at is not None and expected_updated_at != version)
            or not self.storage.update_task(
                task, expected_status=TaskStatus.PENDING_REVIEW, expected_updated_at=version,
            )
        ):
            raise StateTransitionError(
                "Task changed before approval",
                TaskStatus.PENDING_REVIEW.value, TaskStatus.COMPLETED.value, task.id,
            )
        self._publish_status_change(task, TaskStatus.PENDING_REVIEW, notes)
        return task

    async def approve_task_async(
        self, task_id: str, reviewer: str, notes: str | None = None
    ) -> Task:
        """Run an approval outside the event loop."""
        return await asyncio.to_thread(self.approve_task, task_id, reviewer, notes)

    def record_artifact(
        self,
        task_id: str,
        artifact: ArtifactEvidence,
        *,
        claim_id: str | None = None,
        expected_updated_at: str | None = None,
        dry_run: bool = False,
    ) -> Task:
        """Replace one producer's evidence for a key without retaining stale truth."""
        task = self.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(f"Task '{task_id}' not found", task_id)
        self._validate_owner(task, claim_id)
        if task.status in {TaskStatus.ARCHIVED, TaskStatus.CANCELLED, TaskStatus.FAILED}:
            raise ValidationError("Reopen the task before recording evidence")
        if task.phase == TaskPhase.BLOCKED or self._waiting_for_answer(task):
            raise ValidationError("Unblock the task before recording evidence")
        version = task.updated_at
        if expected_updated_at is not None and expected_updated_at != version:
            raise ValidationError("Task changed before recording artifact")
        item = prepare_artifact(task, artifact, workspace=self.artifact_root)
        task.artifact_evidence = [
            prior for prior in task.artifact_evidence if prior.key != item.key
        ] + [item]
        if dry_run:
            return task
        task.updated_at = datetime.utcnow().isoformat()
        if not self.storage.update_task(
            task, expected_status=task.status, expected_updated_at=version
        ):
            raise ValidationError("Task changed before recording artifact")
        self._publish_event(
            "task_artifact_recorded",
            {"task_id": task.id, "key": item.key, "valid": item.valid},
        )
        return task

    def mark_task_execution_ready_for_review(
        self,
        task_id: str,
        executor_id: str = "runmode",
        response: str = "",
        task_prompt: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        claim_id: str | None = None,
        *,
        expected_updated_at: str | None = None,
        dry_run: bool = False,
    ) -> Task:
        """Mark a successful task execution as DONE and ready for review.

        This is the ProjectManager-owned bridge for execution paths that run a
        project task outside WorkflowOrchestrator but still need to persist the
        canonical ITUV lifecycle transition. It intentionally stops at
        PENDING_REVIEW; approval to COMPLETED is a separate review action.
        """
        task = self.storage.get_task(task_id)
        if not task:
            raise TaskNotFoundError(f"Task '{task_id}' not found", task_id)

        if expected_updated_at is not None and expected_updated_at != task.updated_at:
            raise ValidationError("Task changed before submitting review")
        if task.status in {TaskStatus.PENDING_REVIEW, TaskStatus.COMPLETED}:
            if claim_id is not None and not any(
                entry.to_state == TaskStatus.RUNNING and entry.user_id == claim_id
                for entry in task.transition_history[-2:]
            ):
                raise StateTransitionError(
                    "Task was finalized by another worker",
                    task.status.value, TaskStatus.PENDING_REVIEW.value, task_id,
                )
            return task

        if self._waiting_for_answer(task):
            raise StateTransitionError(
                "A clarification is still open",
                task.status.value, TaskStatus.PENDING_REVIEW.value, task.id,
            )
        if task.phase == TaskPhase.BLOCKED:
            raise StateTransitionError(
                "Unblock the task before submitting for review",
                task.status.value, TaskStatus.PENDING_REVIEW.value, task.id,
            )
        if task.status not in {TaskStatus.ACTIVE, TaskStatus.RUNNING}:
            raise StateTransitionError(
                f"Cannot mark task execution ready for review from status {task.status.value}",
                task.status.value,
                TaskStatus.PENDING_REVIEW.value,
                task_id,
            )

        self._validate_owner(task, claim_id)
        previous, version = task.status, task.updated_at
        if not task.get_current_execution():
            task.start_execution(
                executor_id=executor_id,
                task_prompt=task_prompt or f"Project task execution: {task.title}",
                context={
                    key: value for key, value in (context or {}).items()
                    if key != "task_evidence"
                },
            )

        task.complete_current_execution(
            ExecutionResult.SUCCESS,
            response=response,
        )

        if not self.storage.update_task(
            task, expected_status=previous, expected_updated_at=version,
            review_context=context or {}, preview_review=dry_run,
        ):
            raise StateTransitionError(
                "Task changed before review could be recorded",
                previous.value, TaskStatus.PENDING_REVIEW.value, task_id,
            )
        if dry_run:
            return task
        self._publish_event("task_status_changed", {
            "task_id": task.id,
            "old_status": TaskStatus.RUNNING.value,
            "new_status": TaskStatus.PENDING_REVIEW.value,
            "reason": "Execution successful; pending review",
        })
        return task

    async def mark_task_execution_ready_for_review_async(
        self,
        task_id: str,
        executor_id: str = "runmode",
        response: str = "",
        task_prompt: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        claim_id: str | None = None,
    ) -> Task:
        """Async version of mark_task_execution_ready_for_review."""
        return await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: self.mark_task_execution_ready_for_review(
                task_id=task_id,
                executor_id=executor_id,
                response=response,
                task_prompt=task_prompt,
                context=context,
                claim_id=claim_id,
            ),
        )

    async def update_task_status_async(
        self, 
        task_id: str, 
        new_status: TaskStatus, 
        reason: Optional[str] = None,
        user_id: Optional[str] = None
    ) -> bool:
        """Async version of update_task_status."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.update_task_status, task_id, new_status, reason, user_id
        )
    
    def validate_phase_transition(
        self,
        task: Task,
        new_phase: TaskPhase,
        *,
        claim_id: str | None = None,
    ) -> None:
        """Validate the same snapshot used by a dry run or conditional write."""
        self._validate_owner(task, claim_id)
        task.validate_phase_transition(new_phase)
        if self._waiting_for_answer(task) and task.phase != new_phase:
            raise StateTransitionError(
                "Answer the open clarification before changing phase",
                task.phase.value, new_phase.value, task.id,
            )
        if (
            task.status == TaskStatus.ACTIVE and new_phase == TaskPhase.IMPLEMENT
            and self._is_task_blocked(task)
        ):
            raise StateTransitionError(
                "Task is blocked", task.phase.value, new_phase.value, task.id
            )

    def update_task_phase(
        self,
        task_id: str,
        new_phase: TaskPhase,
        reason: Optional[str] = None,
        *,
        claim_id: str | None = None,
        expected_updated_at: str | None = None,
        owner: str | None = None,
    ) -> bool:
        """Apply a legal ITUV edge to the current owner and task generation."""
        task = self.storage.get_task(task_id)
        if not task:
            raise TaskNotFoundError(f"Task '{task_id}' not found", task_id)
        if expected_updated_at is not None and task.updated_at != expected_updated_at:
            return False
        if claim_id is not None and not self.owns_task(task, claim_id):
            return False
        self.validate_phase_transition(task, new_phase, claim_id=claim_id)
        old_phase = task.phase
        if old_phase == new_phase:
            return True
        version = task.updated_at
        if task.status == TaskStatus.ACTIVE and new_phase == TaskPhase.IMPLEMENT:
            # Recheck dependency readiness and bind the Run inside the writer lock.
            if self.claim_task(
                task_id, owner=owner, reason=reason, expected_updated_at=version
            ) is None:
                return False
        else:
            task.set_phase(new_phase, reason)
            if not self.storage.update_task(
                task, expected_status=task.status, expected_updated_at=version
            ):
                return False
        self._publish_event("task_phase_changed", {
            "task_id": task.id,
            "old_phase": old_phase.value,
            "new_phase": new_phase.value,
            "reason": reason,
        })
        return True

    async def update_task_phase_async(
        self,
        task_id: str,
        new_phase: TaskPhase,
        reason: Optional[str] = None,
        *,
        claim_id: str | None = None,
    ) -> bool:
        """Async version of update_task_phase."""
        return await asyncio.to_thread(
            self.update_task_phase, task_id, new_phase, reason, claim_id=claim_id
        )
    
    def resolve_task_recipe(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Resolve a task's declared usage recipe from its blueprint source."""
        task = self.storage.get_task(task_id)
        if not task:
            raise TaskNotFoundError(f"Task '{task_id}' not found", task_id)

        if not task.recipe:
            return None

        if not task.blueprint_source:
            raise ValidationError(
                f"Task '{task.id}' declares recipe '{task.recipe}' but has no blueprint source",
                field="blueprint_source",
                value=task.recipe,
            )

        blueprint_path = Path(task.blueprint_source)
        if not blueprint_path.is_absolute():
            blueprint_path = self.workspace_path / blueprint_path

        blueprint_path = blueprint_path.resolve()
        if not blueprint_path.is_relative_to(self.workspace_path.resolve()):
            raise ValidationError("Blueprint lies outside the project workspace")
        if not blueprint_path.is_file():
            raise ValidationError(
                f"Blueprint source not found for task '{task.id}': {blueprint_path}",
                field="blueprint_source",
                value=str(blueprint_path),
            )

        from .blueprint_parser import BlueprintParseError, BlueprintParser

        parser = BlueprintParser(base_path=blueprint_path.parent)
        try:
            blueprint = parser.parse_file(blueprint_path)
        except BlueprintParseError as exc:
            raise ValidationError(
                f"Failed to parse blueprint source for task '{task.id}': {exc}",
                field="blueprint_source",
                value=str(blueprint_path),
            ) from exc

        for recipe in blueprint.recipes:
            if recipe.get("name") == task.recipe:
                return recipe

        raise ValidationError(
            f"Recipe '{task.recipe}' not found for task '{task.id}'",
            field="recipe",
            value=task.recipe,
        )

    async def resolve_task_recipe_async(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Async version of resolve_task_recipe."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.resolve_task_recipe, task_id
        )
    
    def list_tasks(
        self,
        project_id: Optional[str] = None,
        status: Optional[TaskStatus] = None,
        parent_task_id: Optional[str] = None
    ) -> List[Task]:
        """List tasks with optional filtering."""
        return self.storage.list_tasks(project_id, status, parent_task_id)
    
    async def list_tasks_async(
        self,
        project_id: Optional[str] = None,
        status: Optional[TaskStatus] = None,
        parent_task_id: Optional[str] = None
    ) -> List[Task]:
        """Async version of list_tasks."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.list_tasks, project_id, status, parent_task_id
        )
    
    def get_active_tasks(self) -> List[Task]:
        """Get all active tasks across all projects."""
        return self.storage.get_active_tasks()
    
    async def get_active_tasks_async(self) -> List[Task]:
        """Async version of get_active_tasks."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.get_active_tasks
        )
    
    def get_next_task(self, project_id: Optional[str] = None) -> Optional[Task]:
        """Return the next executable task.

        Args:
            project_id: If provided, limit the search to tasks within this
                project.  When *None* (default) the search spans **all** active
                tasks (legacy behaviour).
        """
        active_tasks = self.get_active_tasks()

        # Optional project-scoped filtering
        if project_id is not None:
            active_tasks = [t for t in active_tasks if t.project_id == project_id]

        if not active_tasks:
            return None

        # Filter out tasks that are blocked by dependencies
        occupied = self.storage.one_shot_task_ids()
        unblocked_tasks = [
            task for task in active_tasks
            if task.id not in occupied and self.can_schedule(task)
            and not self._is_task_blocked(task)
        ]
        if not unblocked_tasks:
            return None

        # Choose the highest-priority task (lower number = higher priority)
        unblocked_tasks.sort(key=lambda t: (t.priority, t.created_at))
        return unblocked_tasks[0]
    
    async def get_next_task_async(self, project_id: Optional[str] = None) -> Optional[Task]:
        """Async wrapper for ``get_next_task`` with optional project filter."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.get_next_task, project_id
        )
    
    # ==================== Advanced Features ====================
    
    def plan_project_from_spec(self, spec_text: str, project_name: Optional[str] = None) -> Dict[str, Any]:
        """Create a project plan from a natural language specification.
        
        This is a placeholder for future implementation that would:
        1. Route spec through the Engine for analysis
        2. Receive a JSON work breakdown structure  
        3. Bulk-insert projects and tasks with dependencies
        
        Args:
            spec_text: Natural language project specification
            project_name: Optional project name override
            
        Returns:
            Dictionary with project and task creation results
        """
        # For now, return a placeholder structure
        logger.warning("plan_project_from_spec is not yet implemented")
        return {
            "status": "not_implemented",
            "message": "This feature will be implemented in a future version",
            "spec_text": spec_text[:100] + "..." if len(spec_text) > 100 else spec_text
        }
    
    def get_project_metrics(self, project_id: str) -> Dict[str, Any]:
        """Get comprehensive metrics for a project."""
        project = self.storage.get_project(project_id)
        if not project:
            raise ProjectNotFoundError(f"Project '{project_id}' not found", project_id)
        
        tasks = self.list_tasks(project_id)
        
        # Calculate basic metrics
        total_tasks = len(tasks)
        completed_tasks = len([t for t in tasks if t.status == TaskStatus.COMPLETED])
        active_tasks = len([t for t in tasks if t.status == TaskStatus.ACTIVE])
        failed_tasks = len([t for t in tasks if t.status == TaskStatus.FAILED])
        
        completion_rate = completed_tasks / total_tasks if total_tasks > 0 else 0.0
        
        # Calculate execution metrics
        total_executions = sum(len(t.execution_history) for t in tasks)
        total_tokens = sum(
            sum(r.tokens_used.values()) for t in tasks for r in t.execution_history
        )
        
        return {
            "project_id": project_id,
            "project_name": project.name,
            "total_tasks": total_tasks,
            "completed_tasks": completed_tasks,
            "active_tasks": active_tasks,
            "failed_tasks": failed_tasks,
            "completion_rate": completion_rate,
            "total_executions": total_executions,
            "total_tokens": total_tokens,
            "created_at": project.created_at,
            "updated_at": project.updated_at
        }
    
    # ==================== Helper Methods ====================
    
    def _generate_id(self, text: str) -> str:
        """Generate a unique ID based on text and timestamp."""
        timestamp = datetime.utcnow().isoformat()
        content = f"{text}_{timestamp}_{uuid.uuid4().hex[:8]}"
        return hashlib.sha256(content.encode()).hexdigest()[:16]
    
    def _validate_dependencies(
        self,
        dependencies: List[str],
        project_id: Optional[str],
        task_id: Optional[str] = None,
    ) -> None:
        """Validate task dependencies exist and reject cycles immediately."""
        for dep_id in dependencies:
            dep_task = self.storage.get_task(dep_id)
            if not dep_task:
                raise TaskNotFoundError(f"Dependency task '{dep_id}' not found", dep_id)
            
            # Ensure dependency is in same project (or both are independent)
            if dep_task.project_id != project_id:
                raise DependencyError(
                    "Dependency task must be in the same project", dep_id
                )

            if task_id and dep_id == task_id:
                raise DependencyError(
                    f"Dependency cycle detected for task {task_id}: self-dependency", dep_id
                )

        if task_id:
            self._validate_project_dependency_graph(
                project_id=project_id,
                dependency_overrides={task_id: dependencies},
            )
        
        logger.debug("Validated %s dependencies for task %s", len(dependencies), task_id)

    def _validate_project_dependency_graph(
        self,
        project_id: Optional[str],
        dependency_overrides: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        """Validate a project dependency graph, including prospective overrides."""
        dependency_overrides = dependency_overrides or {}

        if project_id is None:
            tasks = [task for task in self.list_tasks() if task.project_id is None]
        else:
            tasks = self.list_tasks(project_id)

        graph = {task.id: task.dependencies for task in tasks}
        graph.update(dependency_overrides)
        self._check_dependency_cycles(graph)

    @staticmethod
    def _check_dependency_cycles(graph: dict[str, list[str]]) -> None:
        """Check a scheduling snapshot without loading optional DAG export tools."""
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            cycle = " -> ".join(exc.args[1])
            raise DependencyError(f"Dependency cycle detected: {cycle}") from exc
    
    def _is_dependency_satisfied(
        self,
        dependency: TaskDependency,
        dependency_task: Optional[Task],
    ) -> bool:
        """Evaluate whether a dependency edge is satisfied."""
        if not dependency_task:
            return False

        if dependency.policy == DependencyPolicy.COMPLETION_REQUIRED:
            return dependency_task.status == TaskStatus.COMPLETED

        if dependency.policy == DependencyPolicy.REVIEW_READY_OK:
            return (
                dependency_task.phase == TaskPhase.DONE
                and dependency_task.status
                in {TaskStatus.PENDING_REVIEW, TaskStatus.COMPLETED}
            )

        if dependency.policy == DependencyPolicy.ARTIFACT_READY:
            if not dependency.artifact_key:
                return False

            return dependency_task.id == dependency.task_id and artifact_ready(
                self.artifact_root, dependency_task, dependency.artifact_key
            )

        return False

    def get_unsatisfied_dependencies(
        self,
        task: Task,
        task_map: Optional[Dict[str, Task]] = None,
    ) -> List[Dict[str, Any]]:
        """Return dependency details that currently block a task."""
        return self._get_unsatisfied_dependencies(task, task_map)

    def _get_unsatisfied_dependencies(
        self,
        task: Task,
        task_map: Optional[Dict[str, Task]] = None,
    ) -> List[Dict[str, Any]]:
        """Return dependency details that currently block a task."""
        if not task.dependencies:
            return []

        dependency_specs = task.dependency_specs or [
            TaskDependency(task_id=dep_id)
            for dep_id in task.dependencies
        ]

        blockers: List[Dict[str, Any]] = []
        for dependency in dependency_specs:
            dep_task = (
                task_map.get(dependency.task_id)
                if task_map is not None
                else self.storage.get_task(dependency.task_id)
            )
            if self._is_dependency_satisfied(dependency, dep_task):
                continue

            blockers.append({
                "task_id": dependency.task_id,
                "policy": dependency.policy.value,
                "artifact_key": dependency.artifact_key,
                "status": dep_task.status.value if dep_task else None,
                "phase": dep_task.phase.value if dep_task else None,
                "title": dep_task.title if dep_task else None,
            })

        return blockers

    @staticmethod
    def _waiting_for_answer(task: Task) -> bool:
        """An open clarification is resumed explicitly, never by the scheduler."""
        return any(
            isinstance(item, dict) and item.get("status") == "open"
            for item in (task.metadata or {}).get("clarification_requests", []) or []
        )

    @classmethod
    def can_schedule(cls, task: Task) -> bool:
        """Check local eligibility before checking the task's dependencies."""
        return (
            task.status == TaskStatus.ACTIVE
            and task.phase == TaskPhase.PENDING
            and not cls._waiting_for_answer(task)
        )

    def _is_task_blocked(self, task: Task) -> bool:
        """Check if a task is blocked by incomplete dependencies."""
        return (
            task.phase == TaskPhase.BLOCKED
            or self._waiting_for_answer(task)
            or bool(self._get_unsatisfied_dependencies(task))
        )
    
    def _publish_event(self, event_type: str, data: Dict[str, Any]) -> None:
        """Publish an event if EventBus is available."""
        if self._event_bus:
            try:
                # Check if we're in an async context
                try:
                    loop = asyncio.get_running_loop()
                    # We're in an async context, schedule the coroutine as a task
                    asyncio.create_task(self._event_bus.publish(event_type, data))
                except RuntimeError:
                    # No running event loop, try to create one
                    try:
                        loop = asyncio.new_event_loop()
                        asyncio.set_event_loop(loop)
                        loop.run_until_complete(self._event_bus.publish(event_type, data))
                        loop.close()
                    except Exception as e:
                        logger.debug(f"Could not publish event {event_type}: {e}")
            except Exception as e:
                logger.debug(f"Failed to publish event {event_type}: {e}")
        else:
            logger.debug(f"Event {event_type} not published (EventBus not available)")
    
    # ==================== DAG Scheduling ====================
    
    def build_dag(self, project_id: str) -> nx.DiGraph:
        """Build the dependency DAG for a project from the stored tasks.

        The graph is rebuilt on every call. Tasks are also written directly
        through ``storage`` by other modules, so a cached graph could not be
        kept in step with them.

        Args:
            project_id: Project ID to build DAG for.

        Returns:
            NetworkX DiGraph with tasks as nodes and dependencies as edges.
        """
        tasks = self.list_tasks(project_id)
        dag = _nx().DiGraph()
        
        # Add all tasks as nodes
        for task in tasks:
            dag.add_node(task.id, task=task)
        
        # Add dependency edges (from dependency -> task)
        for task in tasks:
            for dep_id in task.dependencies:
                if dag.has_node(dep_id):
                    dag.add_edge(dep_id, task.id)
        
        # Check for cycles
        if not _nx().is_directed_acyclic_graph(dag):
            cycles = list(_nx().simple_cycles(dag))
            raise DependencyError(
                f"Dependency cycle detected in project {project_id}: {cycles[:3]}"
            )
        
        logger.debug(f"Built DAG for project {project_id}: {len(tasks)} tasks, {dag.number_of_edges()} edges")
        return dag
    
    def get_ready_tasks(self, project_id: str) -> List[Task]:
        """Get tasks that are ready to execute (all dependencies satisfied).
        
        A task is ready if:
        - It's in ACTIVE status
        - All its dependencies are COMPLETED
        - It's not blocked
        
        Args:
            project_id: Project to get ready tasks for.
            
        Returns:
            List of ready tasks, sorted by tie-breakers.
        """
        tasks = self.list_tasks(project_id)
        self._check_dependency_cycles({task.id: task.dependencies for task in tasks})
        task_map = {t.id: t for t in tasks}
        
        ready = []
        occupied = self.storage.one_shot_task_ids()
        for task in tasks:
            if task.id in occupied or not self.can_schedule(task):
                continue

            dependency_specs = task.dependency_specs or [
                TaskDependency(task_id=dep_id)
                for dep_id in task.dependencies
            ]

            all_deps_done = True
            for dependency in dependency_specs:
                dep_task = task_map.get(dependency.task_id)
                if not self._is_dependency_satisfied(dependency, dep_task):
                    all_deps_done = False
                    break

            if all_deps_done:
                ready.append(task)
        
        # Sort by tie-breakers
        return self._sort_by_tie_breakers(ready)
    
    async def get_ready_tasks_async(self, project_id: str) -> List[Task]:
        """Async version of get_ready_tasks."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.get_ready_tasks, project_id
        )
    
    def get_blocked_ready_candidates(self, project_id: str) -> List[Dict[str, Any]]:
        """Return active project tasks blocked only by unsatisfied dependencies."""
        tasks = self.list_tasks(project_id)
        task_map = {task.id: task for task in tasks}
        blocked: List[Dict[str, Any]] = []

        for task in tasks:
            if task.status != TaskStatus.ACTIVE or not task.dependencies:
                continue

            blockers = self._get_unsatisfied_dependencies(task, task_map)
            if blockers:
                blocked.append({
                    "task_id": task.id,
                    "title": task.title,
                    "blueprint_id": task.blueprint_id,
                    "blockers": blockers,
                })

        return blocked

    async def get_blocked_ready_candidates_async(self, project_id: str) -> List[Dict[str, Any]]:
        """Async version of get_blocked_ready_candidates."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.get_blocked_ready_candidates, project_id
        )

    def get_next_task_dag(self, project_id: str) -> Optional[Task]:
        """Get the next task to execute from the DAG frontier.
        
        This is the DAG-aware version of get_next_task that respects
        dependencies and uses tie-breakers for selection.
        
        Args:
            project_id: Project to get next task for.
            
        Returns:
            The highest-priority ready task, or None if no tasks are ready.
        """
        ready = self.get_ready_tasks(project_id)
        return ready[0] if ready else None
    
    async def get_next_task_dag_async(self, project_id: str) -> Optional[Task]:
        """Async version of get_next_task_dag."""
        return await asyncio.get_event_loop().run_in_executor(
            None, self.get_next_task_dag, project_id
        )
    
    def _sort_by_tie_breakers(self, tasks: List[Task]) -> List[Task]:
        """Sort tasks by configured tie-breakers.
        
        Tie-breaker format: "field_direction" where direction is asc or desc.
        Special cases:
        - priority_desc: higher priority score first
        - sequence: alpha < beta < rc < ga
        """
        def sort_key(task: Task) -> Tuple:
            keys = []
            for tb in self._tie_breakers:
                if tb == "priority_desc":
                    # Higher priority score = more urgent
                    keys.append(-task.priority_score())
                elif tb == "due_date_asc":
                    # Earlier due date first, None last
                    keys.append(task.due_date or "9999-99-99")
                elif tb == "sequence":
                    # Sequence order: alpha=1, beta=2, rc=3, ga=4, None=0
                    seq_order = {"alpha": 1, "beta": 2, "rc": 3, "ga": 4}
                    keys.append(seq_order.get(task.sequence, 0) if task.sequence else 0)
                elif tb == "effort_asc":
                    # Lower effort first, None last
                    keys.append(task.effort if task.effort is not None else 999)
                elif tb == "value_desc":
                    # Higher value first, None last
                    keys.append(-(task.value if task.value is not None else 0))
                elif tb == "risk_asc":
                    # Lower risk first, None last
                    keys.append(task.risk if task.risk is not None else 999)
                elif tb == "created_at_asc":
                    keys.append(task.created_at)
            return tuple(keys)
        
        return sorted(tasks, key=sort_key)
    
    def get_dag_stats(self, project_id: str) -> Dict[str, Any]:
        """Get statistics about the project's task DAG.
        
        Args:
            project_id: Project to analyze.
            
        Returns:
            Dictionary with DAG statistics.
        """
        dag = self.build_dag(project_id)
        tasks = self.list_tasks(project_id)
        
        # Count by status
        status_counts = {}
        for task in tasks:
            status_counts[task.status.value] = status_counts.get(task.status.value, 0) + 1
        
        # Count by phase
        phase_counts = {}
        for task in tasks:
            phase_counts[task.phase.value] = phase_counts.get(task.phase.value, 0) + 1
        
        # Find critical path (longest path)
        try:
            critical_path = _nx().dag_longest_path(dag)
        except _nx().NetworkXError:
            critical_path = []
        
        # Get frontier (ready tasks)
        ready = self.get_ready_tasks(project_id)
        
        return {
            "project_id": project_id,
            "total_tasks": len(tasks),
            "total_edges": dag.number_of_edges(),
            "status_counts": status_counts,
            "phase_counts": phase_counts,
            "ready_count": len(ready),
            "ready_task_ids": [t.id for t in ready[:10]],
            "critical_path_length": len(critical_path),
            "critical_path": critical_path[:10],
            "is_acyclic": _nx().is_directed_acyclic_graph(dag),
        }
    
    def export_dag_dot(self, project_id: str) -> str:
        """Export the DAG in DOT format for visualization.
        
        Args:
            project_id: Project to export.
            
        Returns:
            DOT format string.
        """
        dag = self.build_dag(project_id)
        
        lines = ["digraph TaskDAG {"]
        lines.append("  rankdir=LR;")
        lines.append("  node [shape=box];")
        
        for node_id in dag.nodes():
            task = dag.nodes[node_id].get("task")
            if task:
                label = f"{task.title[:30]}\\n[{task.status.value}]"
                color = {
                    TaskStatus.COMPLETED: "green",
                    TaskStatus.ACTIVE: "blue",
                    TaskStatus.RUNNING: "orange",
                    TaskStatus.FAILED: "red",
                }.get(task.status, "gray")
                lines.append(f'  "{node_id}" [label="{label}", color="{color}"];')
        
        for src, dst in dag.edges():
            lines.append(f'  "{src}" -> "{dst}";')
        
        lines.append("}")
        return "\n".join(lines)
    
    def set_tie_breakers(self, tie_breakers: List[str]) -> None:
        """Set the tie-breaker order for DAG frontier selection.
        
        Args:
            tie_breakers: List of tie-breaker names in priority order.
                Valid values: priority_desc, due_date_asc, sequence,
                effort_asc, value_desc, risk_asc, created_at_asc
        """
        self._tie_breakers = tie_breakers
        logger.info(f"Set tie-breakers: {tie_breakers}")
    
    # ==================== Blueprint Integration ====================
    
    def sync_blueprint(
        self,
        blueprint: Blueprint,
        project_id: Optional[str] = None,
        create_missing: bool = True,
        update_existing: bool = True,
    ) -> Dict[str, Any]:
        """Sync a Blueprint to the project, creating/updating tasks.
        
        Args:
            blueprint: Parsed Blueprint object.
            project_id: Target project ID. If None, creates a new project.
            create_missing: Create tasks that don't exist.
            update_existing: Update tasks that already exist.
            
        Returns:
            Dictionary with sync results (created, updated, skipped counts).
        """
        # Validate every binding before creating a project or updating any task.
        policy = validate_phase_limits(blueprint.phase_timebox_sec)
        for item in blueprint.items:
            if item.acceptance_checks:
                AcceptancePlan.parse(
                    item.acceptance_criteria, item.acceptance_checks, item.recipe
                )

        # Create or get project
        if project_id is None:
            project = self.create_project(
                name=blueprint.title,
                description=blueprint.overview or f"Project from Blueprint: {blueprint.title}",
                tags=blueprint.labels,
            )
            project_id = project.id
        else:
            project = self.get_project(project_id)
            if not project:
                raise ProjectNotFoundError(f"Project '{project_id}' not found", project_id)
        
        # Get existing tasks by blueprint_id
        existing_tasks = self.list_tasks(project_id)
        existing_by_blueprint = {t.blueprint_id: t for t in existing_tasks if t.blueprint_id}
        if update_existing:
            for item in blueprint.items:
                prior = existing_by_blueprint.get(item.id)
                if (
                    prior and prior.status == TaskStatus.RUNNING
                    and prior.metadata.get(PHASE_LIMITS_KEY, {}) != policy
                ):
                    raise ValidationError("Cannot change timeboxes while a task is running")
                if (
                    prior and prior.status in {
                        TaskStatus.RUNNING, TaskStatus.PENDING_REVIEW,
                        TaskStatus.COMPLETED, TaskStatus.ARCHIVED,
                    }
                    and (item.acceptance_checks or prior.metadata.get("acceptance_checks"))
                    and AcceptancePlan.for_task(prior) != AcceptancePlan.parse(
                        item.acceptance_criteria, item.acceptance_checks, item.recipe
                    )
                ):
                    raise ValidationError("Reopen the task before changing verified criteria")
        
        # Track results
        created = []
        updated = []
        skipped = []
        
        # Build ID mapping for dependencies
        id_mapping: Dict[str, str] = {}  # blueprint_id -> task_id
        for task in existing_tasks:
            if task.blueprint_id:
                id_mapping[task.blueprint_id] = task.id
        
        # First pass: create/update tasks (without dependencies)
        for item in blueprint.items:
            existing = existing_by_blueprint.get(item.id)
            
            if existing:
                if update_existing:
                    version = existing.updated_at
                    self._update_task_from_blueprint_item(existing, item, blueprint)
                    if not self.storage.update_task(
                        existing, expected_status=existing.status, expected_updated_at=version
                    ):
                        raise ValidationError("Task changed while syncing its Blueprint")
                    updated.append(item.id)
                    id_mapping[item.id] = existing.id
                else:
                    skipped.append(item.id)
                    id_mapping[item.id] = existing.id
            elif create_missing:
                # Create new task
                task = self._create_task_from_blueprint_item(item, blueprint, project_id)
                self.storage.create_task(task)
                created.append(item.id)
                id_mapping[item.id] = task.id
            else:
                skipped.append(item.id)
        
        # Second pass: resolve dependencies
        dependency_updates: Dict[str, List[str]] = {}
        dependency_spec_updates: Dict[str, List[TaskDependency]] = {}
        for item in blueprint.items:
            task_id = id_mapping.get(item.id)
            if not task_id:
                continue
            
            task = self.storage.get_task(task_id)
            if not task:
                continue
            
            # Resolve dependency IDs
            resolved_deps = []
            resolved_specs: List[TaskDependency] = []
            source_specs = item.dependency_specs or [
                TaskDependency(task_id=dep_blueprint_id)
                for dep_blueprint_id in item.depends_on
            ]
            for dep_spec in source_specs:
                dep_task_id = id_mapping.get(dep_spec.task_id)
                if dep_task_id:
                    resolved_deps.append(dep_task_id)
                    resolved_specs.append(
                        TaskDependency(
                            task_id=dep_task_id,
                            policy=dep_spec.policy,
                            artifact_key=dep_spec.artifact_key,
                        )
                    )
                else:
                    logger.warning(
                        f"Dependency {dep_spec.task_id} not found for task {item.id}"
                    )

            dependency_updates[task.id] = resolved_deps
            dependency_spec_updates[task.id] = resolved_specs

        self._validate_project_dependency_graph(
            project_id=project_id,
            dependency_overrides=dependency_updates,
        )

        for task_id, resolved_deps in dependency_updates.items():
            task = self.storage.get_task(task_id)
            if not task:
                continue

            resolved_specs = dependency_spec_updates.get(task_id, [])
            if (
                resolved_deps != task.dependencies
                or resolved_specs != task.dependency_specs
            ):
                version = task.updated_at
                task.dependencies = resolved_deps
                task.dependency_specs = resolved_specs
                task.updated_at = datetime.utcnow().isoformat()
                if not self.storage.update_task(
                    task, expected_status=task.status, expected_updated_at=version
                ):
                    raise ValidationError("Task changed while syncing dependencies")

        result = {
            "project_id": project_id,
            "blueprint_title": blueprint.title,
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "total_items": len(blueprint.items),
        }
        
        self._publish_event("blueprint_synced", result)
        logger.info(f"Synced blueprint '{blueprint.title}': {len(created)} created, {len(updated)} updated")
        
        return result
    
    def _create_task_from_blueprint_item(
        self,
        item: BlueprintItem,
        blueprint: Blueprint,
        project_id: str,
    ) -> Task:
        """Create a Task from a BlueprintItem."""
        now = datetime.utcnow().isoformat()
        
        # Convert priority string to int
        priority_map = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        priority = priority_map.get(item.priority.lower(), 2)
        
        return Task(
            id=self._generate_id(item.title),
            title=item.title,
            description=item.description,
            status=TaskStatus.ACTIVE,
            created_at=now,
            updated_at=now,
            priority=priority,
            project_id=project_id,
            parent_task_id=None,  # Will be set if parent_id is resolved
            tags=item.labels,
            dependencies=[],  # Will be resolved in second pass
            dependency_specs=[],
            due_date=item.due_date,
            acceptance_criteria=item.acceptance_criteria,
            blueprint_id=item.id,
            blueprint_source=item.source_file,
            metadata={
                **blueprint_wait_policy(item, blueprint),
                PHASE_LIMITS_KEY: dict(blueprint.phase_timebox_sec),
                **({"acceptance_checks": item.acceptance_checks} if item.acceptance_checks else {}),
            },
            phase=TaskPhase.PENDING,
            effort=item.effort,
            value=item.value,
            risk=item.risk,
            sequence=item.sequence,
            agent_role=item.agent_role if item.agent_role else blueprint.default_agent_role,
            required_tools=item.required_tools if item.required_tools else blueprint.default_required_tools,
            skills=item.skills if item.skills else blueprint.default_skills,
            parallelizable=item.parallelizable,
            batch=item.batch,
            recipe=item.recipe,
            assignees=item.assignees,
        )
    
    def _update_task_from_blueprint_item(
        self,
        task: Task,
        item: BlueprintItem,
        blueprint: Blueprint,
    ) -> None:
        """Update a Task from a BlueprintItem."""
        task.title = item.title
        task.description = item.description
        task.tags = item.labels
        task.due_date = item.due_date
        task.acceptance_criteria = item.acceptance_criteria
        task.effort = item.effort
        task.value = item.value
        task.risk = item.risk
        task.sequence = item.sequence
        task.agent_role = item.agent_role if item.agent_role else blueprint.default_agent_role
        task.required_tools = item.required_tools if item.required_tools else blueprint.default_required_tools
        task.skills = item.skills if item.skills else blueprint.default_skills
        task.parallelizable = item.parallelizable
        task.batch = item.batch
        task.recipe = item.recipe
        task.assignees = item.assignees
        task.metadata.pop("blueprint_clarification_timeout_seconds", None)
        task.metadata.update(blueprint_wait_policy(item, blueprint))
        task.metadata[PHASE_LIMITS_KEY] = dict(blueprint.phase_timebox_sec)
        task.metadata.pop("acceptance_checks", None)
        if item.acceptance_checks:
            task.metadata["acceptance_checks"] = item.acceptance_checks
        task.updated_at = datetime.utcnow().isoformat()
        
        # Convert priority string to int
        priority_map = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        task.priority = priority_map.get(item.priority.lower(), 2)
    
    # ==================== Context and Integration ====================
    
    def add_project_context(
        self, 
        project_id: str, 
        content: str, 
        context_type: str = "notes",
        filename: Optional[str] = None
    ) -> Path:
        """Add context content to a project's context directory.
        
        Args:
            project_id: ID of the project
            content: Content to add
            context_type: Type of context (notes, docs, research, etc.)
            filename: Optional filename override
            
        Returns:
            Path to the created context file
            
        Raises:
            ProjectNotFoundError: If project doesn't exist
        """
        project = self.storage.get_project(project_id)
        if not project:
            raise ProjectNotFoundError(f"Project '{project_id}' not found", project_id)
        
        if not project.context_path:
            raise ProjectError("Project has no context path configured", project_id)
        
        # Create context file
        if not filename:
            timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            filename = f"{context_type}_{timestamp}.md"
        
        context_file = project.context_path / filename
        
        # Write content with markdown context wrapper
        wrapped_content = f"# {context_type.title()}\n\n<context>\n{content}\n</context>\n"
        context_file.write_text(wrapped_content)
        
        logger.info(f"Added context to project {project_id}: {filename}")
        return context_file
