# PenguinClient API reference

`PenguinClient` is an asynchronous Python client. It owns a local runtime and
uses the configured model provider. For the blocking agent or persisted
RunMode task workflows, see [Python entry points](../usage/python_api_reference.md).

## Quick start

```python
import asyncio

from penguin import PenguinClient


async def main() -> None:
    async with PenguinClient() as client:
        answer = await client.chat("How can I test an asynchronous iterator?")
        print(answer)


if __name__ == "__main__":
    asyncio.run(main())
```

## Initialization and shutdown

`PenguinClient(model=None, provider=None, workspace_path=None)` uses named
arguments. The legacy `config_path` attribute is retained for compatibility.
It does not load a separate configuration. Use the application's normal
[configuration](../configuration.md).

Enter `async with PenguinClient()` or call `await client.initialize()`.
For an already initialized client, `await create_client(...)` is an async
factory. Always close a manually managed client.

```python
from penguin import create_client


async def model_names() -> list[str]:
    client = await create_client()
    try:
        return [model.name for model in await client.list_models()]
    finally:
        await client.close()
```

Repeated initialization shares the same active core. Closing a client ends
its streams, stops owned workers and flushes its session stores. Repeated
closure is safe. Application-wide provider pools have a separate lifetime.
When sharing `client.core` with `PenguinAPI` or `PenguinAgentAsync`, finish
those calls before closing the owning client.

## Chat and conversation methods

```python
from contextlib import aclosing

from penguin import ChatOptions, PenguinClient


async def inspect_image(client: PenguinClient, path: str) -> str:
    return await client.chat("Describe the image", ChatOptions(image_path=path))


async def stream_text(client: PenguinClient, message: str) -> None:
    async with aclosing(client.stream_chat(message)) as chunks:
        async for text in chunks:
            print(text, end="", flush=True)
```

`await client.chat(message, options=None)` returns a string. Ordinary text
uses the core's message path. An image without an iteration budget uses one
turn with tool execution disabled. Supplying `max_iterations` selects the
multi-step engine and its configured tools. In that path, setting
`context={"tools_enabled": False}` requests a single turn without tools.

`client.stream_chat(message, options=None)` returns an async iterator of
assistant text. It uses the engine stream, which may use tools. A nonstreaming
reply yields one chunk. Failed streams raise `PenguinError` with code
`CHAT_FAILED`, including a failure after partial text. A consumer that stops
early should close its iterator with `aclosing`. Use
[PenguinAPI](../usage/python_api_reference.md#penguinapi) for structured
status and typed stream events.

### ChatOptions

| Field | Meaning |
| --- | --- |
| `conversation_id` | Scope a message to a conversation. |
| `agent_id` | Select the intended agent. |
| `context` | Send a dictionary of additional context. |
| `context_files` | Supply paths to context files. |
| `image_path` | Supply a path to one image for a compatible model. |
| `max_iterations` | Set an explicit engine iteration budget. |
| `streaming` | Request provider streaming during `chat`. The return value stays a string. |

Await `create_conversation()` for a new ID, `list_conversations()` for
summaries or `get_conversation(id)` for a saved conversation. The lower-level
`get_conversation_history(id, include_system=True)` is synchronous. Set
`include_system=False` before displaying history to users.
Use `load_context_files(paths)` to attach context files and check the boolean
result. Earlier successful attachments remain in place if a later file fails.

## Checkpoints and models

| Method to await | Result |
| --- | --- |
| `create_checkpoint(name=None, description=None)` | Checkpoint ID or `None` |
| `rollback_to_checkpoint(id)` | Whether restoration succeeded |
| `branch_from_checkpoint(id, name=None, description=None)` | New conversation ID or `None` |
| `list_checkpoints(session_id=None, limit=50)` | `CheckpointInfo` objects with ID, name, description, creation time, type and session ID |
| `cleanup_checkpoints()` | Number of old checkpoints removed |
| `list_models()` | `ModelInfo` objects with ID, name, provider, vision support, output limit and current flag |
| `get_current_model()` | `ModelInfo` or `None` |
| `switch_model(model_id)` | Whether switching succeeded |

Use `ModelInfo.max_output_tokens` for the generation limit. The compatibility
property `max_tokens` returns the same value.

## Task execution

```python
from penguin import PenguinClient, TaskOptions


async def investigate(client: PenguinClient, prompt: str) -> dict:
    options = TaskOptions(name="Investigation", max_iterations=4)
    return await client.execute_task(prompt, options)
```

`execute_task` starts a free-form Engine task with the supplied prompt,
name, context and iteration limit. `start_run_mode(options, event_callback)`
uses `TaskOptions.name`, `description`, `context`, `continuous` and
`time_limit`. For a saved project task with human input, use
[PenguinAPI.run_task and resume_with_clarification](../usage/python_api_reference.md#project-tasks-and-clarifications).

## Diagnostics

`get_system_info()`, `get_system_status()`, `get_token_usage()` and
`get_checkpoint_stats()` are async methods returning dictionaries. Model
availability and subscription access still depend on your provider account.
