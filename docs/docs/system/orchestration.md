# Project workflows

For an operator-approved review with independent readers and reviewers, see
[Read-only audit workflows](dynamic-workflows.md). Audit runs leave project
task status and review decisions unchanged.

A workflow runs one active project task through implementation, tests, usage
checks and verification. A successful run submits the task for review.
Only a separate project review can mark the task `COMPLETED`.

## Start a native workflow

Use a workspace you trust to execute project code. In the CLI, use
`/workflow start <task_id>`. The remaining commands take the returned workflow
ID, except for `/workflow list`.

| Command | Behavior |
| --- | --- |
| `/workflow status <workflow_id>` | Show the active phase and progress |
| `/workflow pause <workflow_id>` | Pause before the next phase or review submission |
| `/workflow resume <workflow_id>` | Continue a paused run in its owning process |
| `/workflow cancel <workflow_id>` | Request cancellation and release the current claim |
| `/workflow list` | List recent workflows in this workspace |

The web API uses `POST /api/v1/workflows` with a JSON body such as
`{"task_id": "task-123"}`. Use `GET /api/v1/workflows/{workflow_id}` for
status. Send `POST` to the corresponding `/pause`, `/resume` or `/cancel`
subpath to control a live workflow.

In an application with an initialized Penguin core, bind the native backend
to that core before dispatch. The worker uses the project's existing engine,
task manager and permission-aware tool manager.

```python
from penguin.orchestration import OrchestrationConfig, get_backend

backend = get_backend(
    OrchestrationConfig(backend="native"),
    workspace_path=core.project_manager.workspace_path,
)
backend.set_core(core)
workflow_id = await backend.start_workflow(task_id)
info = await backend.get_workflow_status(workflow_id)
phases = await backend.query_workflow(workflow_id, "phase_results")
```

## What the checks establish

| Phase | Required evidence | Default timeout |
| --- | --- | --- |
| Implement | The engine returns a successful task result and an explicit `done` finish signal. Partial, blocked and implicit results fail. | 600 s |
| Test | The workspace pytest run exits successfully and emits a JUnit XML report with at least one executed case and no failures. An empty suite, only skipped tests or missing evidence fails. | 300 s |
| Use | If the task declares a recipe, it resolves from a blueprint inside the workspace. Every approved shell step must exit successfully. A task without a recipe records the phase as inapplicable. | 180 s |
| Verify | The current claim, ordered phase evidence, test counts and declared recipe must agree. The project manager must accept submission for review. | 120 s |

Set phase durations on `OrchestrationConfig.phase_timeouts` in the worker.
Keep pytest installed in the worker's Python environment. Permission denial,
unsupported steps and missing tools prevent submission. A passing test run
provides evidence for the reviewer. A reviewer still needs to check whether
the tests exercise each acceptance criterion.

## Ownership and recovery

An atomic SQLite claim rechecks dependencies before execution. If two
schedulers select the same task, only the owner runs the engine. A stale
owner cannot move a reassigned task to review. See the
[project API](../api_reference/project_api.md) for claim and release methods.

The native backend stores workflow state and compact per-phase evidence in
`workflow_state.db` under the workspace. It keeps pending pause and resume
controls in the owning process. A pause lets the current phase finish.
Cancelling before submission requeues the owned task. A failed gate leaves
the owned task failed. Inspect its evidence and any workspace changes before
retrying. A command that timed out may already have performed work.

Attaching a core reconciles interrupted native runs only when the local
owner process is confirmed gone. This preserves an already submitted result
and releases incomplete claims. A remote host, a live or reused PID, or an
older record with no owner is inconclusive. Native workflows cannot resume
mid-phase after a process exit. The snapshot storage API is separate from
the phase evidence and does not restore a running engine.
