# Python embedding surface audit

The refresh covers the public in-process clients, their ownership rules and
the saved project task lifecycle. The [usage guide](../../docs/docs/usage/python_api_reference.md)
and [client reference](../../docs/docs/api_reference/python_api_reference.md)
are the consumer contracts.

## Composition and lifetime

| Entry point | Extension boundary | Lifetime |
| --- | --- | --- |
| `PenguinAgent` | Calls the same methods as the async agent. Accepts model, provider and workspace. | One thread-bound event loop. Close before leaving the creating thread. |
| `PenguinAgentAsync` | Construct around an injected core, or create one with `await create()`. Tool dispatch and schema visibility use the active execution context. | A borrowed core remains open. Closing an owned core stops workers and flushes session stores. |
| `PenguinClient` | Accepts model, provider and workspace. Exposes `client.core` to compose higher-level methods with existing managers. | `initialize` and `close` serialize creation and teardown. The client owns its core and text streams. |
| `PenguinAPI` | Accepts an injected core. Its methods use the core's project manager, process dispatcher and RunMode. | Borrows a supplied core or the shared web core. Starts no HTTP server. |
| `ProjectManager` | Direct project and task writes. Async variants offload blocking work. | Bind the manager to the same workspace as the runtime using it. |

Extend a running client by composition. Pass `client.core` into
`PenguinAPI` or `PenguinAgentAsync`. A wrapper can supply a named agent,
observe typed chunk callbacks, or constrain the tool-enabled path. Tool
execution stays behind ToolManager's schema and permission policy. A listed
schema alone cannot grant permission. External tools use trusted MCP setup.
The library does not expose a registration decorator for arbitrary Python
callbacks. Provider adapters and the low-level registry remain internal
integration points.

The process-wide provider pools are shared across clients. Closing one
wrapper leaves those pools intact. A cancelled text stream closes its
producer and observes late exceptions. A transport ignoring cancellation
can continue closing after the bounded wait. Cancellation is never proof that
a provider rejected a request.

## Result and lifecycle contracts

- Agent and client `chat` return strings. The agent's `run_task` and the
  client's `execute_task` accept free-form prompts and return Engine results.
- `PenguinAPI.chat` and saved-task methods return structured results.
  Their common fields are `status`, `completion_type`, `message`, `iterations`
  and `action_results`. Chat includes `assistant_response`. Structured
  provider failures use public metadata. Stream failures raise `PenguinError`.
- `PenguinAPI.run_task` selects a saved ID or unambiguous title, preserves
  phase and clarification state and reports known task, project and run IDs.
  Its `waiting_input` response includes the open question for the same run.
  The first valid answer can resume it through Python or REST. A stale
  question, wrong scope, blank answer or second submission cannot start work.
  `pending_review` still requires the review workflow.
- Conversation history reads do not activate a session. Project and task
  inspections expose detached dictionaries with private notes, scope
  fingerprints and prior answers removed.
- Explicit client image and iteration options reach the real process
  dispatcher. Image-only chat disables tools. Ordinary client text still
  uses the legacy message facade, which can represent failures in the returned
  text. Use `PenguinAPI` when structured failures are required.
- The legacy `PenguinClient.config_path` attribute does not load an alternate
  configuration. No general plugin registry, asynchronous project manager
  wrapper or remote Python transport is implied by these contracts.

## Offline verification

Run the following in an isolated test profile. The integration cases here use
fake processors and temporary SQLite databases.

```powershell
uv run --no-sync pytest -q tests/api/test_embedding_documentation.py tests/api/test_embedding_agents.py tests/api/test_embedding_client.py tests/api/test_embedding_chat.py tests/api/test_embedding_tasks.py
uv run --no-sync pytest -q tests/api/test_penguin_api_surface.py tests/test_agent_lifecycle.py tests/test_api_client.py tests/test_package_exports.py tests/library_public_surface_test.py
uv run --no-sync pytest -q tests/test_phase1_integration.py -m e2e
```

The checks cover imports in independent processes, public method signatures
in documentation, borrowed and owned lifetimes, worker failure during cleanup,
scope changes, bounded stream cancellation, callback exceptions, suppression
of native and parsed tool calls, project restart, concurrent replies and a
Python-to-REST clarification race.
