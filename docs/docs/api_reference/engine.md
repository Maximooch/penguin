# Engine

The `Engine` is the coordination layer for Penguin's reasoning and action loops. `PenguinCore` constructs and references it, but the Engine owns the loop-level behavior: model calls, tool/action execution, stop conditions, task execution, streaming callbacks, and MessageBus routing.

## Purpose

-   **Centralized Loop Management:** Provides dedicated methods (`run_single_turn`, `run_task`) for handling both single interaction cycles and multi-step autonomous tasks.
-   **Decoupling:** Separates the core reasoning loop logic from `PenguinCore`, making the system more modular and testable.
-   **State Management:** Maintains light run-time state related to the execution loop (e.g., start time, iteration count).
-   **Extensibility:** Supports pluggable `StopCondition`s to control the termination of autonomous tasks based on various criteria (e.g., token budget, wall clock time).
-   **Streaming Support:** Offers methods (`stream`) for handling streaming responses from the LLM provider.

## Initialization

The `Engine` is initialized during `PenguinCore` startup and requires several key components:

-   `EngineSettings`: Configuration object defining default behaviors (retries, timeouts, etc.).
-   `ConversationManager`: For accessing and managing conversation history.
-   `APIClient`: For making calls to the language model.
-   `ToolManager`: For accessing available tools.
-   `ActionExecutor`: For executing parsed actions.
-   `stop_conditions` (Optional): A sequence of `StopCondition` objects.

If Engine initialization fails, higher-level execution paths should fail clearly rather than hiding the problem behind a second loop implementation.

## Key Methods

- `async run_single_turn(prompt: str, *, tools_enabled: bool = True, streaming: Optional[bool] = None)`
  Executes a single cycle: user prompt → LLM reasoning → optional tool execution → response. Returns a dictionary containing the assistant's response and any action results.
- `async run_response(prompt: str, *, image_path: Optional[str] = None, max_iterations: Optional[int] = None, streaming: Optional[bool] = None, stream_callback: Optional[Callable[[str], None]] = None) -> Dict[str, Any]`
  Conversational helper that loops until the model stops taking actions. Useful for natural chat flows where each iteration is saved as a separate message.
- `async run_task(task_prompt: str, *, image_path: Optional[str] = None, max_iterations: Optional[int] = None, task_context: Optional[Dict[str, Any]] = None, task_id: Optional[str] = None, task_name: Optional[str] = None, completion_phrases: Optional[List[str]] = None, on_completion: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None, enable_events: bool = True, message_callback: Optional[Callable[[str, str], Awaitable[None]]] = None) -> Dict[str, Any]`
  Runs a multi-step reasoning/action loop with optional EventBus integration. The loop stops when a `StopCondition` triggers, `completion_phrases` are detected, or an explicitly configured maximum-iteration limit is reached. Omitting `max_iterations` does not add a Penguin-local limit.
- `async stream(prompt: str)`
  Initiates a streaming response for the given prompt, yielding chunks as they arrive.
- `async spawn_child(purpose: str = "child", inherit_tools: bool = False, shared_conversation: bool = False) -> Engine`
  Spawns a child engine (currently runs in-process) with optional tool and conversation sharing.

## Recovering an interrupted background task

Set `PENGUIN_OPENAI_TRANSPORT=background` explicitly to run native OpenAI
tasks in background mode. OpenAI can retain the response for retrieval.
Choose a stable task ID when calling `run_task`. After a process exit, load
the original managed session and use the same agent, account, model,
workspace and spending settings.

```python
result = await engine.resume_background_task(
    "update-index",
    session_id=original_session_id,
    agent_id="default",
)
```

Supply the original `task_context` if it was nonempty. Penguin verifies its
digest. The resumed loop keeps the original start time, iteration and token
limits, billed usage, completion phrases and earlier action results.
Previously delivered callbacks and task start events are not repeated.

When the status is `reconciliation_required`, inspect the reason before
continuing.

* `unknown_provider_acceptance` means the process exited before it saved a
  response ID. Check the provider record and supply its `response_id` on the
  next resume call. Penguin verifies the opaque request marker before
  accepting the response. Without a matching record the task stays paused.
* `unknown_tool_outcome` includes a `pending_tools` mapping keyed by call ID.
  Check the affected resource or process independently. Supply the verified
  outcome, including the exact name and argument hash from that mapping.
  Valid statuses are `completed`, `error` and `cancelled`. Each output can
  contain up to 32,000 characters. Penguin saves partial resolutions and
  waits for the whole admitted batch before continuing in provider order.

```python
# Use only after separately confirming the write succeeded.
confirmed = {
    **result["pending_tools"][call_id],
    "status": "completed",
    "output": "Verified the expected content in the index.",
}
result = await engine.resume_background_task(
    "update-index",
    session_id=original_session_id,
    resolutions={call_id: confirmed},
)
```

Checkpoints live under `.background-tasks` in the local session store. They
include bounded tool results, so treat this directory as private. A lock
allows one active owner per session. Settled tasks remove their checkpoint.
Session exports and older `openai_background_id` entries alone cannot
authorize resumption. For an older response, use
`uv run python -m penguin.llm.openai_background inspect RESP_ID` to retrieve
it without executing tools. The output may contain sensitive content.

## Stop Conditions

The `run_task` loop can be controlled by `StopCondition` objects passed during initialization or added later. Built-in conditions include:

-   `TokenBudgetStop`: Stops if the conversation context exceeds a token limit.
-   `WallClockStop`: Stops if the task runs longer than a specified duration.
-   `ExternalCallbackStop`: Stops based on the result of a custom asynchronous callback function.

## Events and Callbacks

`run_task` publishes progress via an optional EventBus. Callbacks (`message_callback`, `on_completion`) allow real‑time streaming of tool output and custom handling of task completion.

## Integration with Core and RunMode

-   **PenguinCore:** `PenguinCore.process` is a compatibility entrypoint backed by `penguin.core_runtime.process_runtime`; execution delegates to Engine-backed runtime flows.
-   **RunMode:** `RunMode._execute_task` delegates autonomous task execution to `Engine.run_task` and returns explicit errors if Engine is unavailable.
