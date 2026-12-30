# Project Management

Penguin includes a SQLite-backed project management system that provides robust task tracking, hierarchical organization, and integration with Penguin's runtime workflow. This guide covers all aspects of managing projects and tasks in Penguin.

## Overview

The project management system offers:

- **SQLite-backed storage** with ACID transactions for reliability
- **Hierarchical task organization** with dependencies and subtasks
- **Real-time status tracking** with automatic checkpointing
- **Resource constraints** for budget and time management
- **EventBus integration** for real-time updates across CLI and web interfaces
- **CLI, web/API, and Python surfaces** for interacting with the same underlying project/task runtime

## Core Concepts

### Projects
A project is a high-level container for related work with:
- **Name and description** for identification
- **Workspace path** for file organization  
- **Creation and modification timestamps**
- **Associated tasks** and their relationships
- **Overall status** derived from task completion

### Tasks
Tasks are individual work items with:
- **Hierarchical structure** (parent/child relationships)
- **Status tracking** (`active`, `running`, `pending_review`, `completed`, `failed`, `cancelled`, `archived`) plus separate task phases
- **Dependencies** between tasks
- **Resource constraints** (token budgets, time limits)
- **Execution records** with detailed logs
- **Agent assignment** for automated execution

### Dependencies
Tasks can depend on other tasks with:
- **Completion-required dependencies** - the default scheduling gate
- **Typed dependency policies** - Blueprint-driven dependency specs can express stricter semantics such as `artifact_ready`
- **Structured Blueprint diagnostics** - missing dependencies, duplicate IDs, missing acceptance criteria, and cycles are now surfaced explicitly during Blueprint parse/lint flows

## CLI Usage (Current Public Surface)

### Implemented Commands

#### Project
```bash
# Create a project
penguin-cli project create "My Project" [--description/-d TEXT]

# List projects and task counts without provider setup
penguin-cli project list
penguin-cli project list --workspace /path/to/data --json

# Import a Blueprint without executing tasks
penguin-cli project init "Client" --blueprint ./blueprint.md

# Execute an existing project by ID or unique exact name
penguin-cli project start "Client" --no-continuous --time-limit 15

# Delete a project
penguin-cli project delete <PROJECT_ID> [--force/-f]
```

#### Task (within a project)
```bash
# Create a task
penguin-cli project task create <PROJECT_ID> "Task title" [--description/-d TEXT]

# List tasks
penguin-cli project task list [<PROJECT_ID>] [--status/-s STATUS]

# Start / approve / delete
penguin-cli project task start <TASK_ID>      # moves task into the active state
penguin-cli project task answer <TASK_ID>     # prompts for the answer and resumes
penguin-cli project task complete <TASK_ID>   # approves a task that is pending review
penguin-cli project task delete <TASK_ID> [--force/-f]
```

Task status filters are case-insensitive and follow the current lifecycle values (`active`, `running`, `pending_review`, `completed`, `cancelled`, `failed`, `archived`).

### Preview a proposed project

Run `uv run misc/dream_integration_example.py` from a source checkout for an
offline demonstration. The example uses
`penguin.project.specification_preview.preview_markdown` and prints a
structured proposal. It does not create tasks, request model output or approve
work. Use the authenticated `POST /api/v1/specs/parse` endpoint for the same
preview over HTTP. The previous experimental Dream workflow module and its
unwired verification helper have been retired. Review a proposed task list
before starting an execution.

### Run a Markdown project

Save a UTF-8 file named `plan.md` with one title and a flat task list.

```markdown
# Client release

## Tasks
- Document the configuration options
- Check the example configuration against the schema
```

Run `penguin project run plan.md --no-continuous --time-limit 15` to create
a new project and select one ready task. Use `penguin project start "Client release"`
to continue the existing project. The default is continuous execution until
there is no more ready work, a question, a stop, or a failure. The time
limit takes positive whole minutes. Neither command automatically approves
work or creates pull requests.

An `idle` outcome can mean dependencies or review are still outstanding.
`pending_review` means a task is awaiting review. For `waiting_input`, use
`penguin project task answer <TASK_ID>` and answer the prompt. Only the
original execution scope can resume the task. A new run does not answer
or restart a suspended task.

This format accepts up to 500 unique task names in a 512 KiB document.
Use `project init --blueprint` for dependency policies, acceptance criteria,
and recipes. A failed Markdown import leaves no partial task list. After
a successful import, use `project start` to retry execution.

### Time limits

The shortest configured limit applies. Use positive whole minutes for all
three settings. Leaving a setting unset adds no limit at that level.

| Setting | What it limits |
| --- | --- |
| CLI `--time-limit` or HTTP `time_limit` | One invocation, including selection, provider calls and retry delays |
| Project `budget_minutes` | Each invocation in the project, across the ready tasks it selects |
| Task `budget_minutes` | One task attempt, including all turns after a clarification |

Use the Python project manager to set project and task budgets at creation.
A new invocation gets a new project budget. Answering a clarification
resumes the same attempt with its remaining allowance, excluding time spent
waiting for input. The local timer uses a monotonic clock. A timeout requests
cancellation and waits for cleanup. Any external effects already produced
may still be present. A timed-out scheduler claim requires review before
another attempt. A one-shot execution records the outcome without changing
the task's ownership.

### Project HTTP requests

`POST /api/v1/projects/run` accepts exactly one of `markdown_content` or
`spec_path`. Supply a regular UTF-8 `.md` or `.markdown` file inside a
configured root. Relative paths use the selected directory or first
configured root. The result contains the source, import details, and the
same project execution summary as `POST /api/v1/projects/start` with
`{"project_identifier": "Client release"}`.

Both operations accept `continuous`, `time_limit`, `session_id`, and
`directory`. A named session must already exist and its working directory
must match. To answer a question, send `answer` and optionally the expected
`question_id` to `POST /api/v1/tasks/{task_id}/clarification/resume` with
the original credential, session and directory. Changing credentials or
losing the identity key requires operator review. The display label
`answered_by` does not authorize a reply.

## Python API

### Basic Project Management
```python
from pathlib import Path

from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus

workspace = Path("./penguin-workspace")
pm = ProjectManager(workspace)

project = pm.create_project(
    name="Web Application",
    description="Full-stack web app",
)

task = pm.create_task(
    title="Setup FastAPI backend",
    description="Initialize FastAPI project with basic structure",
    project_id=project.id,
    dependencies=[],
    acceptance_criteria=["Backend scaffold exists"],
)

projects = pm.list_projects()
tasks = pm.list_tasks(project_id=project.id)
pm.update_task_status(task.id, TaskStatus.ACTIVE)
```

### Using the same manager in an application

Project workspaces live under the manager root. To combine writes with
[PenguinAPI](python_api_reference.md#penguinapi), create the task through
`client.core.project_manager` and pass `client.core` to `PenguinAPI`. Use
`get_project(id, include_tasks=True)` or `list_tasks(project_id=id)` to
inspect saved state. The inspection helpers return detached dictionaries.

## Web/API Interface

Penguin's web surface is available through `penguin-web` and is no longer a “coming soon” concept.

Current web/API behavior includes:

- REST endpoints for project/task access
- richer task payloads that expose lifecycle truth such as:
  - `status`
  - `phase`
  - dependency fields
  - artifact evidence
  - clarification metadata
- `POST /api/v1/tasks/{task_id}/execute`
  - routes through `RunMode` so non-terminal outcomes like `waiting_input` survive to clients
- `POST /api/v1/tasks/{task_id}/clarification/resume`
  - answers the latest open clarification request and resumes task execution
- `GET /api/v1/events/sse`
  - exposes OpenCode-compatible SSE and now includes clarification-related session status visibility

The web/API surface is still being audited, but it now reflects current runtime truth much more closely than older docs implied.

## Advanced Features

### Checked task artifacts

An `artifact_ready` dependency names a producer task and a specific output key.
First save the file under the **ProjectManager workspace**. Record it while the
worker owns the claim, or as an operator on an unclaimed task.

```python
from penguin.project.models import ArtifactEvidence

artifact = ArtifactEvidence(
    key="client_bundle",
    kind="json",
    path="artifacts/client.json",
    valid=True,
    metadata={
        "required_keys": ["version"],
        "schema": {"type": "object", "properties": {"version": {"type": "integer"}}},
        "max_age_seconds": 3600,
    },
)
pm.record_artifact(task.id, artifact, dry_run=True)
pm.record_artifact(task.id, artifact)
```

For a running task pass the current owner's `claim_id`. The MCP tool
`penguin_ituv_record_artifact` defaults to a preview. Use `dry_run=false` to
save a receipt. Set `valid=false` to retract a receipt, even if the file was
deleted. Keep file contents, tokens and other secrets out of metadata.

| Kind | Required saved evidence |
| --- | --- |
| `file` | Regular file up to 8 MiB |
| `screenshot` | PNG, JPEG, GIF or WebP signature, up to 8 MiB |
| `json` | UTF-8 JSON up to 2 MiB, without duplicate keys or nonfinite numbers |
| `api_response` | Same JSON checks and an integer `status_code` in the 200–299 range |
| `command_output` or `command` | UTF-8 text up to 2 MiB, integer `exit_code` of zero and every literal in `success_markers` |

JSON checks support optional top-level `required_keys` and a local `schema`.
Each schema node needs one `type`. Object nodes allow `properties`, `required`
and boolean `additionalProperties`. Array nodes allow `items`. Unknown keywords
and external references fail validation. Command checks inspect the saved
output and reported exit code. They never execute a command or replace a
permission-checked test or usage run.

Penguin rechecks the file, timestamp and content digest during scheduling and
claiming. The optional positive integer `max_age_seconds` limits the age of
both the receipt and file. Links, private stores, sensitive filenames and
paths outside the current execution scope are ineligible. Requeueing or
claiming the producer retires prior receipts. Record changed files again.
Historical declarations without a verified receipt remain readable, but
they cannot unlock dependencies. MCP `penguin_artifacts_list` with
`valid_only=true` returns only currently eligible receipts.

### Acceptance checks

Use `acceptance_checks` on a YAML or JSON Blueprint task to say which
observation supports each criterion. The key must match the criterion text
exactly. A reviewer handles criteria without a binding.

```yaml
title: Client export
project_key: CLIENT
recipes:
  - name: smoke
    steps:
      - shell: "penguin --help"
tasks:
  - id: CLIENT-1
    title: Export the client
    description: Save a versioned client bundle
    recipe: smoke
    acceptance_criteria:
      - Export passes the version check
      - CLI help opens
      - Client bundle is available
      - Help text is clear
    acceptance_checks:
      Export passes the version check:
        pytest: "tests.test_export::test_version"
      CLI help opens:
        recipe_step: 1
      Client bundle is available:
        artifact: client_bundle
```

Each rule has one source. `pytest` matches the JUnit report's exact
`classname::name`, including any class and parameter suffix. The named case
must execute and pass exactly once. `recipe_step` uses a one-based index
into a declared recipe. Every step still needs permission and a successful
exit. `artifact` refers to a [checked task artifact](#checked-task-artifacts)
recorded by this task's current worker. Declaring the key alone supplies no
evidence. An automated workflow still requires a passing pytest run.

Python callers can pass `acceptance_criteria` and `acceptance_checks` to
`ProjectManager.create_task`. For usage checks include `recipe` and
`blueprint_source` so the manager can resolve the declared commands.

TEST reports later checks as pending. VERIFY reads this attempt's test and
usage results and rechecks artifacts. A missing check stops submission.
`manual_review_count` counts free-text criteria still needing human judgment.
`acceptance_fully_verified` remains false while any such criterion is open.
A task can enter `pending_review` with those criteria, and completing it
always requires an explicit reviewer. Changing a checked file or replacing
the receipt after submission requires a new review.

### Clarification-aware task execution

```python
from penguin import PenguinAPI


async def execute(api: PenguinAPI, task_id: str, session_id: str) -> dict:
    result = await api.run_task(task_id=task_id, session_id=session_id)
    if result["status"] == "waiting_input":
        print(result["clarification"]["question"])
    return result


async def reply(api: PenguinAPI, result: dict, session_id: str, answer: str) -> dict:
    return await api.resume_with_clarification(
        task_id=result["task_id"],
        question_id=result["question_id"],
        session_id=session_id,
        answer=answer,
        answered_by="human",
    )
```

Keep the pending task and question IDs until the user answers. A reply must
match the original task scope, including any directory supplied at launch.
Only one reply can resume the pending run. A run ending in `pending_review`
still needs review before task approval.

### Additional notes
Project templates, richer event-driven integrations, and other higher-level orchestration surfaces remain active design/runtime territory. Prefer the explicit CLI and web/API surfaces documented above when you need current public behavior.

## Database Schema

The project/task storage layer is SQLite-backed, but the exact schema is an implementation detail and may evolve. Prefer the Python and CLI/web surfaces documented above over relying on copied table layouts from older docs.

## Performance and Scaling

Operational tuning details are still evolving. Treat older examples of WAL toggles, template loaders, or higher-level orchestration helpers as implementation notes rather than stable public APIs unless they are explicitly documented in the current CLI/web/Python sections above.


## Workspace Semantics

- `--workspace` uses the **exact provided path**. Penguin does not silently create a child directory under that path.
- When `--workspace` is omitted, Penguin uses its managed default workspace path.
- Project creation output now distinguishes:
  - `Workspace (explicit): ...`
  - `Workspace (default): ...`
  - `Execution root: ...`

This separation is intentional: the execution root and the stored project workspace are related concepts, but they are not the same thing.
