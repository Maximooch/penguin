# Project Management API Reference (v0.1.x)

Penguin's project subsystem manages projects and tasks with a SQLite backend and increasingly explicit lifecycle semantics. Recent work has hardened task status/phase integrity, dependency policy handling, clarification pause/resume flow, and richer web/API surface truth.

---

## Run inspection

`ProjectManager.runs` reads the workspace [Run journal](../usage/task_management.md#run-history).
For a [scheduled occurrence](../usage/gateway.md#inspect-a-scheduled-run),
pass the ID from `penguin schedule runs NAME` to `runs.get(run_id)`,
`runs.events(run_id)`, `runs.evidence(run_id)` or `runs.cancel(run_id)`.
Cancellation requests stop one execution and preserve the recurring schedule.
The event stream records delivery separately from execution.

## Quick-start
```python
from uuid import uuid4

from penguin.project import ProjectManager

pm = ProjectManager(workspace_path="./workspace")

# create project
proj = pm.create_project(name="My Project", description="Demo")
print(proj.id)

# create a task
task = pm.create_task("Initial research", "List open questions", project_id=proj.id)

# Only the scheduler that wins this claim can submit its result.
owner = uuid4().hex
claimed = pm.claim_task(task.id, owner=owner)
if claimed is not None:
    try:
        pm.mark_task_execution_ready_for_review(
            task.id, claim_id=owner, response="Which formats should we support?"
        )
    finally:
        pm.release_task_claim(task.id, owner)

# list tasks
for t in pm.list_tasks(project_id=proj.id):
    print(t.title, t.status)
```

---

## Public classes & enums

| Object | Purpose |
|--------|---------|
| `ProjectManager` | Synchronous helper class for projects & tasks |
| `TaskStatus` | Lifecycle enum including `ACTIVE`, `RUNNING`, `PENDING_REVIEW`, `COMPLETED`, `FAILED`, and related task states |

**Note:** The current build now also includes explicit `TaskPhase`, typed dependency policies, artifact evidence semantics, and clarification metadata in task records. The surface is still evolving, but it is no longer just a thin status-only task tracker.

---

## ProjectManager API (sync)

| Method | Description |
|--------|-------------|
| `create_project(name, description="") -> Project` | Insert new project |
| `list_projects(status: str | None = None) -> list[Project]` | Fetch projects (filter by status optional) |
| `get_project_async(id)` *(internal)* | Used by CLI; callable via `await` pattern |
| `delete_project(project_id) -> bool` | Remove project (fails if tasks exist) |
| `create_task(title, description, project_id=None, parent_task_id=None, priority=0) -> Task` | Add task to project |
| `list_tasks(project_id: str | None = None, status: TaskStatus | None = None) -> list[Task]` | Enumerate tasks |
| `update_task_status(task_id, status: TaskStatus) -> bool` | Change status with lifecycle validation |
| `claim_task(task_id, *, owner) -> Task \| None` | Recheck dependencies and move an eligible active task to running in one SQLite transaction |
| `release_task_claim(task_id, owner, *, failed=False) -> bool` | Requeue or fail a running task only while its claim still belongs to this worker |
| `update_task_phase(task_id, phase, claim_id=owner) -> bool` | Persist ITUV phase changes under the current claim |
| `mark_task_execution_ready_for_review(task_id, claim_id=owner) -> Task` | Record execution evidence and submit the result for review |
| `delete_task(task_id) -> bool` | Remove task |

Each execution needs a unique owner ID. A ready-task listing is a snapshot.
When a claim returns `None`, select a new task before executing any work.
Releasing a claim after submission is a no-op. Approval to `COMPLETED` is a
separate review action. For async callers, `ProjectManager` provides methods
such as `get_task_async` and `mark_task_execution_ready_for_review_async`.

---

## Data objects (lightweight)
Projects and tasks are simple `dataclass`-like records with attributes you can read (`id`, `name`, `description`, `status`, `phase`, dependency fields, metadata`, etc.). They are created by the manager; direct instantiation is **not** guaranteed stable.

---

## Limitations & future work
Current implementation still has important limitations, but the old "no dependency management / graphs" statement is no longer true.

What now exists:
* dependency graphs / DAG readiness evaluation
* typed dependency policies such as `completion_required`, `review_ready_ok`, and `artifact_ready`
* task phase persistence (`TaskPhase`)
* clarification metadata persistence and resume hooks

What is still incomplete or under active hardening:
* broader surface alignment across CLI, web, and library layers
* scheduler-aware waiting semantics for clarification-paused tasks
* larger public docs refresh beyond the current targeted updates
* formal verification work, which is later-stage rather than current v1 scope

---

*Last updated: July 30 2025*

---

## Web/API Surface Notes

The web layer now exposes richer task truth than earlier project API docs implied.

Current task payloads exposed by the web routes include:

- `status`
- `phase`
- `dependencies`
- `dependency_specs`
- `artifact_evidence`
- `recipe`
- `metadata`
- `clarification_requests`

Important route behaviors:

- `POST /api/v1/tasks/{task_id}/execute`
  - now routes through `RunMode` so non-terminal outcomes like `waiting_input` survive to clients
- `POST /api/v1/tasks/{task_id}/clarification/resume`
  - answers the latest open clarification request and resumes execution through the same runtime path
- `GET /api/v1/events/sse`
  - now includes clarification-related session status visibility for web clients

These surface changes matter because a task route that hides clarification, phase, or dependency truth is still a broken project-management interface.
