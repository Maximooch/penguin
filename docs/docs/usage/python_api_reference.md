# Penguin Python API Reference

Install Penguin in your application with `uv add penguin-ai`. In a source
checkout, use `uv sync --locked` and run scripts with `uv run`. Configure a
[model provider](../configuration.md) before making a model request.

Import Penguin through the installed `penguin` package. The same imports work
in a source checkout. The package resolves the runtime on first access and
keeps the caller's module search path intact. `from penguin import config`
consistently returns the configuration module. For the settings dictionary,
use `from penguin.config import config`, or call `penguin.config.load_config()`
to read the current files again. An unqualified `config.yml` in the checkout
root has no automatic precedence. Select one with `PENGUIN_CONFIG_PATH` or
use the documented user and project locations.

Use the [session prompt controls](./prompt_controls.md) to inspect or change
work mode, response style, quality overlays and personality through
`PenguinClient` or `PenguinCore`.

The older `penguin.cognition.CognitionSystem` helper is deprecated. It
accepts completed text and can return parsed legacy actions without executing
them. New applications should use `PenguinClient` for streaming, native tool
calls and lifecycle management. `penguin.system.PenguinState` remains available
for callers that manage pause and resume. The old context contributor helpers
remain disabled. Use the project context policy to select automatic references.

## Choosing a client

| Interface | Use it for | Who owns the runtime |
| --- | --- | --- |
| `from penguin import PenguinAgent` | Blocking single turns, text streams and free-form tasks | The agent owns one event loop on its creating thread. Use `with`. |
| `from penguin import PenguinAgentAsync` | The same operations in a running event loop | `await PenguinAgentAsync.create()` owns a core. `PenguinAgentAsync(core)` borrows it. Use `async with`. |
| `from penguin import PenguinClient` | An async client with [chat options, checkpoints and model selection](../api_reference/python_api_reference.md) | `async with PenguinClient()` starts and closes one core. |
| `from penguin import PenguinAPI` | Chat results, persisted conversations, project tasks and clarification | `PenguinAPI(core)` borrows your core. `PenguinAPI()` borrows the shared web core. Neither starts an HTTP server. |
| `from penguin import ProjectManager` | Create, edit and inspect project data directly | The manager uses the workspace supplied at construction. |

## PenguinAgent

```python
from penguin import PenguinAgent

with PenguinAgent() as agent:
    reply = agent.chat("Explain the project", tools_enabled=False)
    print(reply)
```

`chat(message, *, streaming=False, tools_enabled=True)` returns one string.
The streaming flag controls provider delivery. To read partial text, iterate
`stream(message)`. Use `contextlib.closing` if you might stop early. Use
`run_task(prompt, max_iterations=...)` to send a free-form task to the Engine.
It returns the Engine result dictionary.

Use `new_conversation()` to get a session ID. `load_conversation(id)`
requires an existing session. `list_conversations(limit=20, offset=0)`,
`conversation_stats()` and `delete_conversation(id)` operate on saved sessions.
`checkpoint()`, `list_checkpoints()`, `branch(checkpoint_id)` and
`rollback(checkpoint_id)` delegate to the core's checkpoint manager.

`list_models()`, `current_model()` and `switch_model(model_id)` concern the
active runtime. `max_output_tokens` gives the output limit. `max_tokens`
is its compatibility alias. `token_usage()` reports current usage.

## PenguinAgentAsync

```python
from contextlib import aclosing

from penguin.agent import PenguinAgentAsync


async def display_answer(message: str) -> None:
    async with await PenguinAgentAsync.create() as agent:
        async with aclosing(agent.stream(message)) as chunks:
            async for chunk in chunks:
                print(chunk, end="")
```

Await the other agent methods directly. Closing a wrapper around a borrowed
core closes its streams while leaving the core available to its owner. Explicit
`close()` is safe to repeat. Close the blocking agent on the thread that
created it before leaving that thread.

## PenguinAPI

This asynchronous interface accepts the core from a running client. That lets
multiple pieces of one application share the same configured workspace and
project manager.

```python
from penguin import PenguinAPI, PenguinClient


async def chat_once(message: str) -> str:
    async with PenguinClient() as client:
        api = PenguinAPI(client.core)
        session_id = await api.create_conversation("Example")
        result = await api.chat(
            message, conversation_id=session_id, tools_enabled=False
        )
        if result.get("error"):
            raise RuntimeError(result["message"])
        return result["assistant_response"]
```

### Conversations and streams

- `chat` returns a dictionary with `assistant_response`, `status`,
  `message`, `completion_type`, `iterations` and `action_results`. Check
  `error` for a public provider failure or a short message. A named
  conversation must already exist.
- `tools_enabled=False` requests one turn, omits native tool schemas and
  disables action execution. `image_path` accepts one image. Use
  `max_iterations` for tool-enabled multi-step turns.
- `on_chunk` accepts a sync or async callback taking `text` or
  `(text, message_type)`. Set `include_reasoning=True` to collect the reasoning
  text in the final result when available. `stream_chat` is an async iterator yielding
  `(message_type, text)`, with `PenguinError` on terminal failure. A model
  returning only a final answer yields one assistant event.
- `list_conversations(limit=100, offset=0, search_term=None)` returns
  summaries. `get_conversation_history(id, limit=None)` excludes system
  messages and leaves the active session unchanged. A malformed ID raises
  `ValueError`. An unknown ID raises `KeyError`.
- `get_health()` is synchronous. It reports local readiness without a
  provider request.

### Project tasks and clarifications

`list_projects(status=...)`, `get_project(id, include_tasks=True)`,
`get_task(id)` and `list_tasks(project_id=..., status=..., parent_task_id=...)`
return detached snapshots. A missing lookup returns `None`. Task status accepts
a `TaskStatus` or its string value. Keep task `status` and processing `phase`
separate. Clarification summaries omit prior answers and private scope data.

`run_task(task_id=..., project_id=...)` starts one **existing** project task
through RunMode. The positional `task_description` is a title selector and
must be unambiguous. Named sessions must exist before execution. A directory
must be inside a configured runtime root and match the session's directory.
Penguin checks the saved agent, mode and allowed roots before dispatch. Supply
the same scope when submitting the answer.

```python
from penguin import PenguinAPI


async def start_task(api: PenguinAPI, task_id: str, session_id: str) -> dict:
    result = await api.run_task(task_id=task_id, session_id=session_id)
    if result["status"] == "waiting_input":
        print(result["clarification"]["question"])
    return result


async def answer_task(
    api: PenguinAPI, pending: dict, session_id: str, answer: str
) -> dict:
    return await api.resume_with_clarification(
        pending["task_id"],
        answer,
        question_id=pending["question_id"],
        session_id=session_id,
        answered_by="human",
    )
```

Both methods return `status`, `completion_type`, `message`, `iterations`
and `action_results`, with `task_id`, `project_id` and `run_id` when known.
A pending clarification has `status="waiting_input"` and
`completion_type="clarification_needed"`. The current question supplies
`question_id` and `clarification`. Keep its ID when handing the question to
a person so a delayed reply cannot answer a later question. The first valid
answer resumes the original run. Stale, duplicate and out-of-scope answers
return an error result. `pending_review` still requires a separate review.

When an embedding host uses Penguin's HTTP authentication middleware, the
SDK inherits the verified caller. The same credential can resume that run
through `POST /api/v1/tasks/{task_id}/clarification/resume` after a restart
if the credential identity key and session are still valid. A session ID,
question ID or `answered_by` label alone grants no authority. Keep a plain
local SDK invocation on the SDK for both steps.

Shared status events carry task, question and run IDs. Fetch the task using
the original credential to read the question. Credentials that do not own the
question see its status only. Older persisted questions without a verifiable
reader keep their status but omit their text. The operator's answer goes to
the resumed model turn and stays in the local task record. HTTP task and
project views, SDK snapshots and status events omit the answer.

## ProjectManager

Use [project management](project_management.md#python-api) for direct creation,
status changes and workspace rules. Keep a single runtime owner when combining
project changes with `PenguinAPI` so that both use the same manager.

## PenguinCore (advanced)

Use the core owned by your client for access to the underlying managers.

```python
from penguin import PenguinClient


async def summarize() -> str:
    async with PenguinClient() as client:
        result = await client.core.process(
            "Summarize this repository in three points",
            context={"tools_enabled": False},
        )
        return result["assistant_response"]
```

Key asynchronous methods include the following.

* `process(input_data, *, streaming=False, stream_callback=None)`
* `start_run_mode(name, description=None, continuous=False, time_limit=None)`
* `run_session_goal(session_id, *, max_iterations=None, timeout_seconds=None, directory=None)`

`run_session_goal()` executes an already-persisted active session goal and
returns its updated goal state plus the RunMode result. It does not create a
goal. Create and control the durable goal through the session-goal HTTP surface
or TUI first.
`directory`, when supplied, is a scope assertion. For a legacy session with no
stored directory, the first valid explicit directory is durably bound as its
root; after that it must resolve to the same persisted directory.

```python
from penguin import PenguinCore


async def run_goal(core: PenguinCore, session_id: str) -> None:
    result = await core.run_session_goal(
        session_id,
        max_iterations=8,
        timeout_seconds=600,
    )
    print(result["status"])
    print(result["goal"]["objective"])
```

The target must be a saved session with an active goal. When omitted,
`max_iterations`, `timeout_seconds`, and the goal's cumulative `token_budget`
remain `None`; Penguin supplies no local default or hard maximum. Positive
values explicitly supplied by the caller are enforced. Usage is known only
after a provider response, so the last billed turn can cross an explicitly
configured threshold before the runtime refuses another turn.
If the goal has an explicit [wall-clock budget](daemon.md#timed-session-goals),
each attempt is also limited by the original UTC deadline. On exhaustion the
result reports `time_budget_reached` and includes an evidence summary.
Missing state, lifecycle conflicts, and validation failures are exposed as
typed goal exceptions at this low-level surface and as `404`, `409`, and `422`
through HTTP.

`PenguinCore` primarily handles construction, delegation, and compatibility
methods. Runtime behavior is owned by modules under `penguin.core_runtime`,
`penguin.engine`,
`penguin.run_mode`, and related service/domain packages. Prefer higher-level
client APIs unless you specifically need this compatibility surface.

---

## ToolManager

Use `agent.list_tools()` for the schema names available to the current caller.
`agent.run_tool(name, arguments)` invokes the manager's permission-aware async
dispatcher. A listed tool may still require approval for its arguments.
`list_context_files()` lists available files, and `attach_context_file(path)`
returns whether attachment succeeded.

For an external tool, configure a [trusted MCP server](../system/mcp.md).
For a built-in change, follow the repository's tool schema, policy and handler
contracts. There is no public `ToolManager.register` decorator.
