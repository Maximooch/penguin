# Project workflows

For an operator-approved review with independent readers and reviewers, see
[Read-only audit workflows](dynamic-workflows.md). Audit runs leave project
task status and review decisions unchanged.

A workflow runs one active project task through implementation, tests, usage
checks and verification. A successful run submits the task for review.
Only a separate project review can mark the task `COMPLETED`.

## Phase timeouts

Native and Temporal workers enforce the shortest applicable limit when
running a phase. The operator's `phase_timeouts` and the Blueprint's
[`ituv.phase_timebox_sec`](blueprints.md#ituv-lifecycle-integration) are
positive whole seconds. Task and project budgets apply to the entire
attempt. A timeout cancels the active operation and prevents submission
for review. Check for partial side effects before explicitly retrying.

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
| Verify | The current claim, ordered phase evidence, passed cases and declared recipe must agree. Every bound artifact must still match its saved receipt. | 120 s |

Set phase durations on `OrchestrationConfig.phase_timeouts` in the worker.
Keep pytest installed in the worker's Python environment. Permission denial,
unsupported steps and missing tools prevent submission. Use
[acceptance checks](../usage/project_management.md#acceptance-checks) to bind
individual criteria to specific pytest cases, usage steps or saved files.
The reviewer assesses unbound free text and decides whether to approve.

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

## Temporal workers

Install the optional Python dependencies with
`uv sync --locked --extra orchestration`. Use a dedicated task queue and
worker for each trusted project environment. The client and worker must
agree on the Temporal namespace and queue, project database, workspace
contents, dependencies and permissions. The worker's own core supplies those
resources. Never accept a worker runtime, credential or shell override from
a workflow request.

Start a worker against an existing Temporal service in the intended workspace.

```shell
uv run --extra orchestration python -m penguin.orchestration.temporal.worker --address localhost:7233 --namespace penguin --task-queue penguin-ituv
```

Configure a Python client with the corresponding `OrchestrationConfig`.

```python
from penguin.orchestration import OrchestrationConfig, get_backend

config = OrchestrationConfig(backend="temporal")
config.temporal.auto_start = False
backend = get_backend(config, workspace_path=core.project_manager.workspace_path)
workflow_id = await backend.start_workflow(task_id)
result = await backend.get_workflow_result(workflow_id)
```

Confirm which backend the client returned. The factory falls back to native
when the optional SDK is unavailable. Bind a core explicitly before using a
native backend. The Temporal result call waits for the workflow to finish.
Use `get_workflow_status` for progress.

The Temporal workflow records phase evidence, waits at pause boundaries
and runs submission as a separate activity. Each implementation, test,
usage check and submission has one attempt. An interrupted command might
have changed the workspace even if the worker failed to acknowledge it.
Only claim release can retry automatically. A cancel signal takes effect at
a phase boundary. Wait for a terminal result before assuming the claim was
released. A hard server termination, unavailable worker or exhausted overall
deadline can prevent cleanup. Inspect the task and its owner before retrying.

### Local integration check

Set `PENGUIN_TEST_TEMPORAL_LOCAL=1` for the optional
`tests/test_temporal_workflow_gates.py` integration test. The SDK starts a
temporary loopback development server and may download the server binary.
Set `PENGUIN_TEST_TEMPORAL_PORT` to select a free port. The check uses a fake
engine and real workspace validation, without any provider credentials.
