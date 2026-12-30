"""SQLite-backed storage system for Projects and Tasks.

This module provides persistent storage for the project management system using
SQLite with ACID transactions, supporting both sync and async operations.
"""

import sqlite3
import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, List, Optional, Union
from contextlib import contextmanager

from penguin.runtime.attempts import begin_attempt, record_task_transition
from penguin.runtime.automations import ensure_automation_schema
from penguin.runtime.evidence import admit_review, ensure_evidence_schema
from penguin.runtime.persistence import ensure_run_schema, write_job
from penguin.runtime.verification import recheck_approval

from .models import Project, Task, TaskPhase, TaskStatus, ExecutionRecord, StateTransition
from .runtime_jobs import RuntimeJobRecord
from .exceptions import StateTransitionError, StorageError, ValidationError

logger = logging.getLogger(__name__)


def _json_dumps_safe(value: Any) -> str:
    return json.dumps(value, default=str)


class ProjectStorage:
    """SQLite-backed storage for projects and tasks."""
    
    def __init__(self, db_path: Union[str, Path]):
        """Initialize storage with database path.
        
        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifact_root = self.db_path.parent.resolve()
        
        # Initialize database schema
        self._init_schema()
        
        logger.info(f"Initialized ProjectStorage at {self.db_path}")
    
    def _init_schema(self) -> None:
        """Initialize database schema with tables for projects and tasks."""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Projects table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT,
                    status TEXT DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    workspace_path TEXT,
                    context_path TEXT,
                    tags TEXT,  -- JSON array
                    priority INTEGER DEFAULT 0,
                    metadata TEXT,  -- JSON object
                    budget_tokens INTEGER,
                    budget_minutes INTEGER,
                    start_date TEXT,
                    due_date TEXT
                )
            """)
            
            # Tasks table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT,
                    status TEXT NOT NULL,
                    phase TEXT DEFAULT 'pending',
                    phase_started_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    priority INTEGER DEFAULT 0,
                    project_id TEXT,
                    parent_task_id TEXT,
                    tags TEXT,  -- JSON array
                    dependencies TEXT,  -- JSON array of task IDs
                    due_date TEXT,
                    progress INTEGER DEFAULT 0,
                    metadata TEXT,  -- JSON object
                    artifact_evidence TEXT,  -- JSON array
                    review_notes TEXT,
                    reviewed_by TEXT,
                    reviewed_at TEXT,
                    budget_tokens INTEGER,
                    budget_minutes INTEGER,
                    allowed_tools TEXT,  -- JSON array
                    acceptance_criteria TEXT,  -- JSON array
                    definition_of_done TEXT,
                    blueprint_id TEXT,
                    blueprint_source TEXT,
                    dependency_specs TEXT,
                    recipe TEXT,
                    FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE,
                    FOREIGN KEY (parent_task_id) REFERENCES tasks (id) ON DELETE CASCADE
                )
            """)
            self._ensure_column(conn, "tasks", "phase", "TEXT DEFAULT 'pending'")
            self._ensure_column(conn, "tasks", "phase_started_at", "TEXT")
            self._ensure_column(conn, "tasks", "artifact_evidence", "TEXT")
            self._ensure_column(conn, "tasks", "blueprint_id", "TEXT")
            self._ensure_column(conn, "tasks", "blueprint_source", "TEXT")
            self._ensure_column(conn, "tasks", "dependency_specs", "TEXT")
            self._ensure_column(conn, "tasks", "recipe", "TEXT")
            if "clarification_due_at" not in {
                row["name"] for row in conn.execute("PRAGMA table_info(tasks)")
            }:
                conn.execute("ALTER TABLE tasks ADD COLUMN clarification_due_at TEXT")
                # Examine existing requests once, then use the partial index.
                conn.execute(
                    "UPDATE tasks SET clarification_due_at='' "
                    "WHERE metadata LIKE '%clarification_requests%'"
                )
            self._ensure_column(conn, "tasks", "clarification_scope", "TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_clarifications_due "
                "ON tasks(clarification_due_at) WHERE clarification_due_at IS NOT NULL"
            )
            # Execution records table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS execution_records (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    executor_id TEXT DEFAULT 'system',
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    result TEXT,
                    response TEXT,
                    task_prompt TEXT,
                    iterations INTEGER DEFAULT 0,
                    max_iterations INTEGER DEFAULT 5,
                    tokens_used TEXT,  -- JSON object
                    tools_used TEXT,   -- JSON array
                    execution_context TEXT,  -- JSON object
                    error_details TEXT,
                    FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE CASCADE
                )
            """)
            
            # State transitions table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS state_transitions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    from_state TEXT NOT NULL,
                    to_state TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    reason TEXT,
                    user_id TEXT,
                    FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE CASCADE
                )
            """)
            # Runtime job records table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime_jobs (
                    job_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    project_id TEXT,
                    task_id TEXT,
                    session_id TEXT,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    cancel_requested INTEGER DEFAULT 0,
                    cancel_reason TEXT,
                    result_summary TEXT,
                    result_json TEXT,
                    error TEXT,
                    metadata_json TEXT
                )
            """)
            ensure_run_schema(conn)
            ensure_evidence_schema(conn)
            ensure_automation_schema(conn)
            
            # Indexes for better query performance
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project_id ON tasks (project_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks (status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_parent_id ON tasks (parent_task_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_execution_records_task_id ON execution_records (task_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_state_transitions_task_id ON state_transitions (task_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runtime_jobs_project_id ON runtime_jobs (project_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runtime_jobs_task_id ON runtime_jobs (task_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runtime_jobs_status ON runtime_jobs (status)")
            
            conn.commit()
    
    @contextmanager
    def _get_connection(self):
        """Get database connection with proper error handling."""
        conn = None
        try:
            conn = sqlite3.connect(str(self.db_path))
            conn.row_factory = sqlite3.Row  # Enable column access by name
            yield conn
        except sqlite3.Error as e:
            if conn:
                conn.rollback()
            raise StorageError(f"Database error: {e}")
        finally:
            if conn:
                conn.close()
    
    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        """Ensure a table column exists for lightweight schema evolution."""
        existing = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # Project operations
    
    def create_project(
        self, project: Project, *, tasks: list[Task] | None = None
    ) -> None:
        """Publish a project and any imported tasks in the same transaction."""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM projects WHERE name=?", (project.name,)
            ).fetchone():
                raise ValidationError("Project name already exists", field="name")
            conn.execute("""
                INSERT INTO projects (
                    id, name, description, status, created_at, updated_at,
                    workspace_path, context_path, tags, priority, metadata,
                    budget_tokens, budget_minutes, start_date, due_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                project.id, project.name, project.description, project.status,
                project.created_at, project.updated_at,
                str(project.workspace_path) if project.workspace_path else None,
                str(project.context_path) if project.context_path else None,
                json.dumps(project.tags) if project.tags else None,
                project.priority,
                json.dumps(project.metadata) if project.metadata else None,
                project.budget_tokens, project.budget_minutes,
                project.start_date, project.due_date
            ))
            for task in tasks or []:
                if task.project_id != project.id:
                    raise ValidationError("Initial task belongs to another project")
                self._insert_task(conn, task)
            conn.commit()
    
    def get_project(self, project_id: str) -> Optional[Project]:
        """Get a project by ID."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            
            if not row:
                return None
            
            return self._row_to_project(row)
    
    def get_project_by_name(self, name: str) -> Optional[Project]:
        """Get a project by name."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM projects WHERE name = ? LIMIT 2", (name,)
            ).fetchall()
            
            if len(rows) != 1:
                return None
            return self._row_to_project(rows[0])
    
    def update_project(self, project: Project) -> None:
        """Update an existing project."""
        with self._get_connection() as conn:
            conn.execute("""
                UPDATE projects SET
                    name = ?, description = ?, status = ?, updated_at = ?,
                    workspace_path = ?, context_path = ?, tags = ?, priority = ?,
                    metadata = ?, budget_tokens = ?, budget_minutes = ?,
                    start_date = ?, due_date = ?
                WHERE id = ?
            """, (
                project.name, project.description, project.status, project.updated_at,
                str(project.workspace_path) if project.workspace_path else None,
                str(project.context_path) if project.context_path else None,
                json.dumps(project.tags) if project.tags else None,
                project.priority,
                json.dumps(project.metadata) if project.metadata else None,
                project.budget_tokens, project.budget_minutes,
                project.start_date, project.due_date,
                project.id
            ))
            conn.commit()
    
    def delete_project(self, project_id: str) -> None:
        """Delete a project and all its tasks."""
        with self._get_connection() as conn:
            conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            conn.commit()
    
    def list_projects(self, status: Optional[str] = None) -> List[Project]:
        """List all projects, optionally filtered by status."""
        query = "SELECT * FROM projects"
        params = []

        if status:
            query += " WHERE status = ?"
            params.append(status)

        query += " ORDER BY created_at DESC"

        with self._get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_project(row) for row in rows]

    @staticmethod
    def projects_with_counts(db_path: Path) -> list[dict[str, Any]]:
        """Read project summaries in one query without initializing or migrating."""
        if not db_path.exists():
            return []
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT p.id,p.name,p.status,p.created_at,COUNT(t.id) AS task_count "
                "FROM projects p LEFT JOIN tasks t ON t.project_id=p.id "
                "GROUP BY p.id ORDER BY p.created_at DESC,p.id"
            )]
        finally:
            conn.close()

    # Task operations

    def create_task(self, task: Task) -> None:
        """Create a new task in the database."""
        with self._get_connection() as conn:
            self._insert_task(conn, task)
            conn.commit()

    def sync_blueprint_tasks(
        self,
        project_id: str,
        prepare: Callable[[list[Task]], tuple[list[Task], list[Task]]],
    ) -> None:
        """Resolve and publish a graph against one locked project snapshot."""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM projects WHERE id = ?", (project_id,)
            ).fetchone():
                raise ValidationError("Project disappeared during Blueprint sync")
            previous = {
                row["id"]: self._row_to_task(row)
                for row in conn.execute(
                    "SELECT * FROM tasks WHERE project_id = ?", (project_id,)
                )
            }
            created, changed = prepare(list(previous.values()))
            for task in created:
                if task.project_id != project_id:
                    raise ValidationError("Blueprint task belongs to another project")
                self._insert_task(conn, task)
            for task in changed:
                old = previous.get(task.id)
                if (
                    not old
                    or task.project_id != project_id
                    or old.status != task.status
                    or old.phase != task.phase
                    or old.status != TaskStatus.ACTIVE
                    or old.phase != TaskPhase.PENDING
                    or self.one_shot_active(conn, task.id)
                ):
                    raise ValidationError("Cannot edit an owned or reviewed Blueprint task")
                task.validate_state()
                # Authoring never replaces task state, history, approval or evidence.
                updated = conn.execute(
                    """UPDATE tasks SET title=?, description=?, priority=?, tags=?,
                       due_date=?, metadata=?, acceptance_criteria=?, recipe=?,
                       dependencies=?, dependency_specs=?, updated_at=?
                       WHERE id=? AND project_id=? AND updated_at=? AND status=?""",
                    (
                        task.title, task.description, task.priority,
                        json.dumps(task.tags), task.due_date, json.dumps(task.metadata),
                        json.dumps(task.acceptance_criteria), task.recipe,
                        json.dumps(task.dependencies),
                        json.dumps([edge.to_dict() for edge in task.dependency_specs]),
                        task.updated_at, task.id, project_id, old.updated_at,
                        old.status.value,
                    ),
                )
                if updated.rowcount != 1:
                    raise ValidationError("Task changed while syncing its Blueprint")
            conn.commit()

    def _insert_task(self, conn: sqlite3.Connection, task: Task) -> None:
        """Validate and insert one task in the caller's transaction."""
        task.validate_state()
        if task.status == TaskStatus.PENDING_REVIEW:
            raise StateTransitionError(
                "Create the task before submitting review evidence",
                "new", "pending_review", task.id,
            )
        conn.execute("""
            INSERT INTO tasks (
                id, title, description, status, phase, phase_started_at,
                created_at, updated_at, priority, project_id, parent_task_id,
                tags, dependencies, due_date, progress, metadata, artifact_evidence,
                review_notes, reviewed_by, reviewed_at, budget_tokens,
                budget_minutes, allowed_tools, acceptance_criteria,
                definition_of_done, blueprint_id, blueprint_source, dependency_specs, recipe
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            task.id, task.title, task.description, task.status.value,
            task.phase.value, task.phase_started_at,
            task.created_at, task.updated_at, task.priority,
            task.project_id, task.parent_task_id,
            json.dumps(task.tags) if task.tags else None,
            json.dumps(task.dependencies) if task.dependencies else None,
            task.due_date, task.progress,
            json.dumps(task.metadata) if task.metadata else None,
            json.dumps([artifact.to_dict() for artifact in task.artifact_evidence]) if task.artifact_evidence else None,
            task.review_notes, task.reviewed_by, task.reviewed_at,
            task.budget_tokens, task.budget_minutes,
            json.dumps(task.allowed_tools) if task.allowed_tools else None,
            json.dumps(task.acceptance_criteria) if task.acceptance_criteria else None,
            task.definition_of_done, task.blueprint_id, task.blueprint_source,
            json.dumps([spec.to_dict() for spec in task.dependency_specs]) if task.dependency_specs else None,
            task.recipe
        ))

        if (task.metadata or {}).get("clarification_requests"):
            conn.execute(
                "UPDATE tasks SET clarification_due_at='' WHERE id=?", (task.id,)
            )

        for record in task.execution_history:
            self._insert_execution_record(conn, record)

        for transition in task.transition_history:
            self._insert_state_transition(conn, task.id, transition)

    def get_task(self, task_id: str) -> Optional[Task]:
        """Get a task by ID with full execution history."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()

            if not row:
                return None

            execution_rows = conn.execute(
                "SELECT * FROM execution_records WHERE task_id = ? ORDER BY started_at",
                (task_id,)
            ).fetchall()

            transition_rows = conn.execute(
                "SELECT * FROM state_transitions WHERE task_id = ? ORDER BY timestamp",
                (task_id,)
            ).fetchall()

            return self._row_to_task(row, execution_rows, transition_rows)

    def get_task_by_title(self, title: str, project_id: Optional[str] = None) -> Optional[Task]:
        """Get a task by title, optionally within a specific project."""
        query = "SELECT * FROM tasks WHERE title = ?"
        params = [title]

        if project_id:
            query += " AND project_id = ?"
            params.append(project_id)

        with self._get_connection() as conn:
            row = conn.execute(query, params).fetchone()

            if not row:
                return None

            task_id = row["id"]
            execution_rows = conn.execute(
                "SELECT * FROM execution_records WHERE task_id = ? ORDER BY started_at",
                (task_id,)
            ).fetchall()

            transition_rows = conn.execute(
                "SELECT * FROM state_transitions WHERE task_id = ? ORDER BY timestamp",
                (task_id,)
            ).fetchall()

            return self._row_to_task(row, execution_rows, transition_rows)

    def dependency_tasks(
        self, conn: sqlite3.Connection, task: Task
    ) -> dict[str, Task]:
        """Read upstream records from the same snapshot as the task."""
        dependencies = {}
        for dependency_id in task.dependencies:
            dependency = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (dependency_id,)
            ).fetchone()
            if dependency is not None and dependency["project_id"] == task.project_id:
                dependencies[dependency_id] = self._row_to_task(dependency)
        return dependencies

    @staticmethod
    def one_shot_active(conn: sqlite3.Connection, task_id: str) -> bool:
        """A one-shot RunMode worker can own an otherwise active task."""
        return conn.execute(
            "SELECT 1 FROM runtime_jobs WHERE task_id=? AND kind='runmode_task' "
            "AND status IN ('running','waiting_input','cancelling') LIMIT 1",
            (task_id,),
        ).fetchone() is not None

    def one_shot_task_ids(self) -> set[str]:
        """Find temporary reservations without a per-task query."""
        with self._get_connection() as conn:
            return {
                row["task_id"] for row in conn.execute(
                    "SELECT DISTINCT task_id FROM runtime_jobs WHERE kind='runmode_task' "
                    "AND task_id IS NOT NULL AND status IN ('running','waiting_input','cancelling')"
                )
            }

    def claim_task(
        self,
        task_id: str,
        *,
        ready: Callable[[Task, dict[str, Task]], bool],
        reason: str | None,
        owner: str | None,
    ) -> Task | None:
        """Recheck eligibility and record one ACTIVE to RUNNING transition.

        Hold the SQLite writer lock across the dependency reads and transition.
        A losing scheduler must never rewrite execution records or history.
        """
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND status = 'active'", (task_id,)
            ).fetchone()
            if row is None:
                return None
            task = self._row_to_task(
                row,
                conn.execute(
                    "SELECT * FROM execution_records WHERE task_id = ? ORDER BY started_at",
                    (task_id,),
                ).fetchall(),
                conn.execute(
                    "SELECT * FROM state_transitions WHERE task_id = ? "
                    "ORDER BY timestamp, rowid",
                    (task_id,),
                ).fetchall(),
            )
            if self.one_shot_active(conn, task_id) or not ready(
                task, self.dependency_tasks(conn, task)
            ):
                return None
            if not task.transition_to(TaskStatus.RUNNING, reason, owner):
                return None
            # Every claim starts a new evidence generation, including when an
            # interrupted worker is retried under the same owner identifier.
            for artifact in task.artifact_evidence:
                artifact.valid = False
            updated = conn.execute(
                "UPDATE tasks SET status='running', phase=?, phase_started_at=?, "
                "updated_at=?, artifact_evidence=? "
                "WHERE id = ? AND status = 'active'",
                (
                    task.phase.value, task.phase_started_at, task.updated_at,
                    json.dumps([a.to_dict() for a in task.artifact_evidence]), task_id,
                ),
            )
            if updated.rowcount != 1:
                return None
            self._insert_state_transition(conn, task.id, task.transition_history[-1])
            begin_attempt(conn, task, claimed=True)
            conn.commit()
            return task

    def write_task_definition(
        self,
        task: Task,
        *,
        expected_updated_at: str,
        validate_graph: Callable[[dict[str, list[str]]], None] | None,
        evidence_only: bool,
        preview: bool,
    ) -> None:
        """Publish an idle task edit without replacing claims or history.

        A version check on one task alone cannot prevent two concurrent
        dependency edits from introducing a cycle across different rows.
        """
        task.validate_state()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT 1 FROM tasks WHERE id=? AND project_id IS ? "
                "AND updated_at=? AND status='active' AND phase='pending'",
                (task.id, task.project_id, expected_updated_at),
            ).fetchone()
            if current is None or self.one_shot_active(conn, task.id):
                raise ValidationError("Task changed or is owned by an active Run")
            if validate_graph:
                graph = {
                    row["id"]: json.loads(row["dependencies"] or "[]")
                    for row in conn.execute(
                        "SELECT id, dependencies FROM tasks WHERE project_id IS ?",
                        (task.project_id,),
                    )
                }
                if any(edge not in graph for edge in task.dependencies):
                    raise ValidationError("Dependency not found in this project")
                graph[task.id] = task.dependencies
                validate_graph(graph)
            if preview:
                conn.rollback()
                return
            if evidence_only:
                conn.execute(
                    "UPDATE tasks SET artifact_evidence=?, updated_at=? WHERE id=?",
                    (
                        json.dumps([item.to_dict() for item in task.artifact_evidence]),
                        task.updated_at,
                        task.id,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET recipe=?, metadata=?, dependencies=?, "
                    "dependency_specs=?, updated_at=? WHERE id=?",
                    (
                        task.recipe,
                        json.dumps(task.metadata),
                        json.dumps(task.dependencies),
                        json.dumps([edge.to_dict() for edge in task.dependency_specs]),
                        task.updated_at,
                        task.id,
                    ),
                )
            conn.commit()

    def update_task(
        self,
        task: Task,
        *,
        expected_status: TaskStatus | None = None,
        expected_updated_at: str | None = None,
        review_context: dict[str, Any] | None = None,
        preview_review: bool = False,
    ) -> bool:
        """Write a task and its history only if the supplied snapshot still owns it."""
        task.validate_state()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT status,phase,updated_at FROM tasks WHERE id=?", (task.id,)
            ).fetchone()
            if (
                previous is None
                or (expected_status and previous["status"] != expected_status.value)
                or (expected_updated_at and previous["updated_at"] != expected_updated_at)
            ):
                return False
            old_status, old_phase = TaskStatus(previous["status"]), TaskPhase(
                previous["phase"] or "pending"
            )
            if old_status != TaskStatus.ACTIVE and task.status == TaskStatus.ACTIVE:
                for artifact in task.artifact_evidence:
                    artifact.valid = False
            if (old_status, old_phase) != (task.status, task.phase):
                if self.one_shot_active(conn, task.id):
                    raise StateTransitionError(
                        "An active Run owns the task",
                        old_status.value, task.status.value, task.id,
                    )
                if old_status == task.status:
                    replace(task, phase=old_phase).validate_phase_transition(task.phase)
                elif task.status == TaskStatus.RUNNING:
                    raise StateTransitionError(
                        "Use claim_task to start a task",
                        old_status.value, task.status.value, task.id,
                    )
            if task.status == TaskStatus.COMPLETED and previous["status"] != "completed":
                if previous["status"] != "pending_review" or previous["phase"] != "done":
                    raise StateTransitionError(
                        "Only a pending_review task can be approved",
                        previous["status"], task.status.value, task.id,
                    )
                recheck_approval(conn, self.artifact_root, task)
            if task.status == TaskStatus.PENDING_REVIEW and previous["status"] != "pending_review":
                admit_review(conn, self, task, previous["status"], review_context)
            if preview_review:
                # Review gating may have created a provisional Run and evidence.
                # Dry runs must leave no persistent task, Run or event behind.
                conn.rollback()
                return True
            updated = conn.execute("""
                UPDATE tasks SET
                    title = ?, description = ?, status = ?, phase = ?,
                    phase_started_at = ?, updated_at = ?, priority = ?,
                    parent_task_id = ?, tags = ?, dependencies = ?, due_date = ?,
                    progress = ?, metadata = ?, artifact_evidence = ?, review_notes = ?,
                    reviewed_by = ?, reviewed_at = ?, budget_tokens = ?,
                    budget_minutes = ?, allowed_tools = ?, acceptance_criteria = ?,
                    definition_of_done = ?, blueprint_id = ?, blueprint_source = ?,
                    dependency_specs = ?, recipe = ?
                WHERE id = ? AND (? IS NULL OR status = ?)
                    AND (? IS NULL OR updated_at = ?)
            """, (
                task.title, task.description, task.status.value, task.phase.value,
                task.phase_started_at, task.updated_at, task.priority,
                task.parent_task_id,
                json.dumps(task.tags) if task.tags else None,
                json.dumps(task.dependencies) if task.dependencies else None,
                task.due_date, task.progress,
                json.dumps(task.metadata) if task.metadata else None,
                json.dumps([artifact.to_dict() for artifact in task.artifact_evidence]) if task.artifact_evidence else None,
                task.review_notes, task.reviewed_by, task.reviewed_at,
                task.budget_tokens, task.budget_minutes,
                json.dumps(task.allowed_tools) if task.allowed_tools else None,
                json.dumps(task.acceptance_criteria) if task.acceptance_criteria else None,
                task.definition_of_done, task.blueprint_id, task.blueprint_source,
                json.dumps([spec.to_dict() for spec in task.dependency_specs]) if task.dependency_specs else None,
                task.recipe,
                task.id,
                expected_status.value if expected_status is not None else None,
                expected_status.value if expected_status is not None else None,
                expected_updated_at, expected_updated_at,
            ))
            if updated.rowcount != 1:
                return False

            record_task_transition(conn, self, task, previous["status"])
            conn.execute("DELETE FROM execution_records WHERE task_id = ?", (task.id,))
            for record in task.execution_history:
                self._insert_execution_record(conn, record)

            conn.execute("DELETE FROM state_transitions WHERE task_id = ?", (task.id,))
            for transition in task.transition_history:
                self._insert_state_transition(conn, task.id, transition)

            conn.commit()
            return True

    def delete_task(self, task_id: str) -> None:
        """Delete a task and all its execution records."""
        with self._get_connection() as conn:
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            conn.commit()

    def list_tasks(
        self,
        project_id: Optional[str] = None,
        status: Optional[TaskStatus] = None,
        parent_task_id: Optional[str] = None
    ) -> List[Task]:
        """List tasks with optional filtering."""
        query = "SELECT * FROM tasks WHERE 1=1"
        params = []

        if project_id:
            query += " AND project_id = ?"
            params.append(project_id)

        if status:
            query += " AND status = ?"
            params.append(status.value)

        if parent_task_id:
            query += " AND parent_task_id = ?"
            params.append(parent_task_id)

        query += " ORDER BY created_at DESC"

        with self._get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_task(row) for row in rows]

    def get_active_tasks(self) -> List[Task]:
        """Get all active tasks."""
        return self.list_tasks(status=TaskStatus.ACTIVE)

    def get_task_dependencies(self, task_id: str) -> List[Task]:
        """Get all tasks that this task depends on."""
        task = self.get_task(task_id)
        if not task or not task.dependencies:
            return []

        with self._get_connection() as conn:
            placeholders = ", ".join(["?"] * len(task.dependencies))
            query = f"SELECT * FROM tasks WHERE id IN ({placeholders})"
            rows = conn.execute(query, task.dependencies).fetchall()
            return [self._row_to_task(row) for row in rows]

    # Runtime job operations

    def upsert_runtime_job(self, record: RuntimeJobRecord) -> None:
        """Commit the attempt and its lifecycle event together."""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            write_job(conn, record)
            conn.commit()

    def get_runtime_job(self, job_id: str) -> Optional[RuntimeJobRecord]:
        """Return a durable runtime job record by ID."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM runtime_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return self._row_to_runtime_job(row) if row else None

    def list_runtime_jobs(
        self,
        *,
        status: Optional[str] = None,
        project_id: Optional[str] = None,
        task_id: Optional[str] = None,
        limit: Optional[int] = 50,
    ) -> List[RuntimeJobRecord]:
        """List durable runtime job records with optional filters."""
        query = "SELECT * FROM runtime_jobs WHERE 1=1"
        params: List[Any] = []
        if status:
            query += " AND status = ?"
            params.append(status)
        if project_id:
            query += " AND project_id = ?"
            params.append(project_id)
        if task_id:
            query += " AND task_id = ?"
            params.append(task_id)
        query += " ORDER BY started_at DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(1, int(limit)))
        with self._get_connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_runtime_job(row) for row in rows]

    # Helper methods

    def _insert_execution_record(self, conn: sqlite3.Connection, record: ExecutionRecord) -> None:
        """Insert an execution record into the database."""
        conn.execute("""
            INSERT INTO execution_records (
                id, task_id, executor_id, started_at, completed_at, result,
                response, task_prompt, iterations, max_iterations, tokens_used,
                tools_used, execution_context, error_details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            record.id, record.task_id, record.executor_id, record.started_at,
            record.completed_at, record.result.value if record.result else None,
            record.response, record.task_prompt, record.iterations,
            record.max_iterations,
            json.dumps(record.tokens_used) if record.tokens_used else None,
            json.dumps(record.tools_used) if record.tools_used else None,
            json.dumps(record.execution_context) if record.execution_context else None,
            record.error_details
        ))

    def _insert_state_transition(self, conn: sqlite3.Connection, task_id: str, transition: StateTransition) -> None:
        """Insert a state transition into the database."""
        conn.execute("""
            INSERT INTO state_transitions (
                task_id, from_state, to_state, timestamp, reason, user_id
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (
            task_id, transition.from_state.value, transition.to_state.value,
            transition.timestamp, transition.reason, transition.user_id
        ))

    def _row_to_project(self, row: sqlite3.Row) -> Project:
        """Convert a database row to a Project object."""
        return Project(
            id=row["id"],
            name=row["name"],
            description=row["description"] or "",
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            workspace_path=Path(row["workspace_path"]) if row["workspace_path"] else None,
            context_path=Path(row["context_path"]) if row["context_path"] else None,
            tags=json.loads(row["tags"]) if row["tags"] else [],
            priority=row["priority"],
            metadata=json.loads(row["metadata"]) if row["metadata"] else {},
            budget_tokens=row["budget_tokens"],
            budget_minutes=row["budget_minutes"],
            start_date=row["start_date"],
            due_date=row["due_date"]
        )

    def _row_to_task(
        self,
        row: sqlite3.Row,
        execution_rows: Optional[List[sqlite3.Row]] = None,
        transition_rows: Optional[List[sqlite3.Row]] = None
    ) -> Task:
        """Convert a database row to a Task object."""
        task = Task(
            id=row["id"],
            title=row["title"],
            description=row["description"] or "",
            status=TaskStatus(row["status"]),
            phase=TaskPhase(row["phase"]) if row["phase"] else TaskPhase.PENDING,
            phase_started_at=row["phase_started_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            priority=row["priority"],
            project_id=row["project_id"],
            parent_task_id=row["parent_task_id"],
            tags=json.loads(row["tags"]) if row["tags"] else [],
            dependencies=json.loads(row["dependencies"]) if row["dependencies"] else [],
            due_date=row["due_date"],
            progress=row["progress"],
            metadata=json.loads(row["metadata"]) if row["metadata"] else {},
            artifact_evidence=json.loads(row["artifact_evidence"]) if row["artifact_evidence"] else [],
            review_notes=row["review_notes"],
            reviewed_by=row["reviewed_by"],
            reviewed_at=row["reviewed_at"],
            budget_tokens=row["budget_tokens"],
            budget_minutes=row["budget_minutes"],
            allowed_tools=json.loads(row["allowed_tools"]) if row["allowed_tools"] else None,
            acceptance_criteria=json.loads(row["acceptance_criteria"]) if row["acceptance_criteria"] else [],
            definition_of_done=row["definition_of_done"],
            blueprint_id=row["blueprint_id"],
            blueprint_source=row["blueprint_source"],
            dependency_specs=json.loads(row["dependency_specs"]) if row["dependency_specs"] else [],
            recipe=row["recipe"],
        )

        if execution_rows:
            task.execution_history = [self._row_to_execution_record(r) for r in execution_rows]

        if transition_rows:
            task.transition_history = [self._row_to_state_transition(r) for r in transition_rows]

        return task

    def _row_to_runtime_job(self, row: sqlite3.Row) -> RuntimeJobRecord:
        """Convert a database row to a RuntimeJobRecord object."""
        return RuntimeJobRecord(
            job_id=row["job_id"],
            kind=row["kind"],
            status=row["status"],
            project_id=row["project_id"],
            task_id=row["task_id"],
            session_id=row["session_id"],
            started_at=row["started_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
            cancel_requested=bool(row["cancel_requested"]),
            cancel_reason=row["cancel_reason"],
            result_summary=row["result_summary"],
            result_json=row["result_json"],
            error=row["error"],
            metadata=json.loads(row["metadata_json"]) if row["metadata_json"] else {},
            parent_run_id=row["parent_run_id"],
            attempt_number=row["attempt_number"],
            agent_id=row["agent_id"],
            environment_id=row["environment_id"],
            heartbeat_at=row["heartbeat_at"],
            idempotency_key=row["idempotency_key"],
            status_reason=row["status_reason"],
            cancel_requested_at=row["cancel_requested_at"],
            timeout_seconds=row["timeout_seconds"],
            waiting_seconds=row["waiting_seconds"],
            resume_generation=row["resume_generation"],
            process_owner=json.loads(row["process_owner"]) if row["process_owner"] else None,
            claim_id=row["claim_id"],
            claim_started_at=row["claim_started_at"],
        )

    def _row_to_execution_record(self, row: sqlite3.Row) -> ExecutionRecord:
        """Convert a database row to an ExecutionRecord object."""
        from .models import ExecutionResult

        return ExecutionRecord(
            id=row["id"],
            task_id=row["task_id"],
            executor_id=row["executor_id"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            result=ExecutionResult(row["result"]) if row["result"] else None,
            response=row["response"],
            task_prompt=row["task_prompt"],
            iterations=row["iterations"],
            max_iterations=row["max_iterations"],
            tokens_used=json.loads(row["tokens_used"]) if row["tokens_used"] else {},
            tools_used=json.loads(row["tools_used"]) if row["tools_used"] else [],
            execution_context=json.loads(row["execution_context"]) if row["execution_context"] else {},
            error_details=row["error_details"],
        )

    def _row_to_state_transition(self, row: sqlite3.Row) -> StateTransition:
        """Convert a database row to a StateTransition object."""
        return StateTransition(
            from_state=TaskStatus(row["from_state"]),
            to_state=TaskStatus(row["to_state"]),
            timestamp=row["timestamp"],
            reason=row["reason"],
            user_id=row["user_id"],
        )
