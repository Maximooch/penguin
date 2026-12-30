# Inspecting and steering subagents

Native tools and ActionXML share an executor for each root session. Descendants
stay in that tree when they open their own conversations. Shutting down a core
joins all of its trees. Other runtimes keep running independently.

Python callers can use `get_executor(core, create=False)` to inspect the
current root without creating it. If your code runs outside a request, use
`agent_tree_for(core, root_session_id=session_id)` and enter `tree.activate()`
when starting work. A call with no root session uses the core's unscoped
tree. The no-argument `get_executor()` lookup is available only for services
explicitly injected into an isolated runtime.

The root sessions on a core share a first-in, first-out child queue. Set
`PENGUIN_MAX_CONCURRENT_TASKS` to a positive integer to change its default
of 10 active child turns. Additional turns wait for capacity. A parent
waiting for its descendants returns its slot so even a single-slot runtime
can run a nested child. A wait deadline returns immediately, and the parent
rejoins the queue before its next model call. The `scheduler` section of
`get_agent_status` shows running, queued and waiting turns.

## Shared conversation turns

Penguin serializes writes to each selected conversation on a core, including
direct Python requests and SDK chat. Independent Engine conversations can
run at the same time. The legacy manager without an Engine also serializes
agent switching because it has one active conversation pointer.

An isolated child has its own conversation by default. A child admitted with
`share_session: true` waits for the current writer before consuming a child
slot or starting its execution timeout. A foreground spawn or a wait without
a deadline can hand the transcript to the selected child and any earlier
turns ahead of it in its queue. Other requests remain excluded. Cancelling
the parent during this handoff stops the shared writer before releasing the
conversation.

A timed wait keeps the parent's right to resume writing at its deadline.
While the parent holds the shared conversation, the child stays queued and
the wait may return `wait_timed_out`. The child can run after the parent
returns or starts an unbounded wait. Use an isolated session for background
work that needs to advance while its parent is processing the same request.

## Provider concurrency

All Engine clients and direct `APIClient` calls in one process share a separate
provider queue. Set the limits in the process environment before the first
request. They apply independently of child slots and HTTP connection pools.

| Setting | Example | Scope |
| --- | --- | --- |
| `PENGUIN_MAX_PROVIDER_CALLS` | `10` | All active model calls in this process. Defaults to 10. |
| `PENGUIN_PROVIDER_LIMITS` | `{"openai":4,"openrouter":6}` | All clients of each named provider. |
| `PENGUIN_PROVIDER_ACCOUNT_LIMITS` | `{"openai":2}` | Each credential bucket for that provider. |

Use positive integers. The optional maps default to empty. Every applicable
limit must have capacity before a call runs. OpenRouter and Link routes share
the router's limit across upstream models. Configurations with the same
explicit API key share an account bucket. Implicit credentials, including
subscription clients, share one conservative bucket per provider. Multiple
keys for a single account need an aggregate provider limit. Each worker
process has its own limits.

The oldest eligible request runs first. An account at capacity does not hold
up other eligible accounts. Cancellation removes a waiter before dispatch.
Each attempt releases its slot before retry backoff, tool work or a child
wait. Start a nested request after the active stream ends if it would need the
same last slot. The scheduler rejects that self-wait to prevent a deadlock.

`get_agent_status` includes `stats.provider_scheduler` with active, queued,
available and total capacity. Python callers can use
`get_provider_scheduler().stats(client)` from `penguin.llm.provider_limiter`
for the client's provider and account counts. No credential identifiers are
included in those metrics.

## Spawning a child

HTTP, native tools, ActionXML and the Python facade all reserve an agent ID
before creating its runtime. The initial task stays blocked until the session,
policy and runtime record are ready. A setup failure releases the ID and
removes only the newly allocated child session. Existing history is preserved.

```json
{
  "id": "review-48",
  "display_name": "Audit",
  "request_id": "change-48",
  "context_policy": "task",
  "default_tools": ["read_file", "grep_search"],
  "initial_prompt": "Check the tests for the change in src/api.py",
  "background": true
}
```

For HTTP, include `"parent": "default"` in the example. Agent IDs use
letters, digits, underscores or hyphens and must be unique in the live
runtime. Several children can use the same `display_name`. Retrying the same
`request_id` from one parent execution returns the current child and task
identity. Reusing that ID with a different assignment fails. Agent ownership
and configuration are recorded in `agent-runtime.sqlite3` in the workspace.

Isolated `audit`, `auditor` and `reviewer` personas default to `task` context.
They receive system instructions and the assignment. Set `context_policy` to
`inherit` to include the parent's context messages. Select a configured
endpoint using `model_config_id`. Inline model overrides support generation
settings and reject endpoint URLs and unknown keys.

For independent edits, request an
[isolated worktree](../usage/execution_environments.md#isolated-subagents)
with `"isolation": "worktree"`. A worktree parent automatically gives each
child a separate checkout. Admission and task status expose the environment
ID and review counts. Retrying a task reuses its checkout.

## Controlling a child

All controls use the same root session and check the caller's ancestry.
A returned `runtime_id` can be supplied to prevent a command from acting on
a new agent with a reused name.

| Tool | Required argument | Effect |
| --- | --- | --- |
| `pause_sub_agent` | `id` | Refuse future assignments and let the active task finish. |
| `resume_sub_agent` | `id` | Allow new assignments without replaying a previous one. |
| `cancel_agent_task` | `task_id` | Cancel that attempt, its active descendants and the processes it started. |
| `restart_agent_task` | `task_id` | Rerun a settled assignment in the same runtime as a new attempt. |
| `delete_sub_agent` | `id` | Retire an idle child with no descendants and preserve its history. |

A restart can repeat side effects. Inspect the attempt before restarting,
especially if its outcome is uncertain. The response includes a new `task_id`
and the original `restarts_task_id`. The deprecated `stop_sub_agent` alias
pauses new assignments and cancels the current task together.

HTTP callers can use `POST /api/v1/agents/{agent_id}/control` with an
`action` of `pause`, `resume`, `cancel`, `restart` or `delete`. Include the
`task_id` for cancel and restart. To target an existing root from a separate
administrative connection, pass the `root_session_id` from the spawn receipt.

## Recovering a saved root

After a backend restart, the next child operation for the same root session
loads the committed tree, selected model, context limits, pause flags and
attempt history. A retry of the original spawn returns the initial attempt,
even if later follow-ups finished. Recovery never reruns an assignment.

An isolated child must have an intact conversation with the recorded parent.
For a shared conversation, open the original parent session first. Recovery
uses current local credentials, checks the original endpoint, and enforces
both the saved restrictions and any tighter current policy. Missing settings
or a mismatched conversation stop recovery without replacing saved files.

When a local task's owning process is confirmed gone, its final state becomes
`unknown` with `lifecycle: outcome_uncertain`. Check for existing side effects
before explicitly restarting that task. A live worker, a different host or
an unconfirmed process identity blocks a second runtime from taking ownership.

## Messaging and observation

For a managed child, `send_message` returns a receipt for each recipient and
a `message_ids` map. Use `mode: "message"` to wait for the child's next model
step, or `mode: "steer"` to address only a currently running attempt. Supply
`target_task_id` to bind a steer to an exact attempt. Steering waits for a
safe step boundary after any tool result. It expires when that attempt ends.

Use `mode: "follow_up"` to submit new work. The receipt's `target_task_id`
identifies the new attempt immediately. An idle recipient starts the task,
and a busy recipient queues it in arrival order. Waiting turns use no child
execution slot or provider admission. Cancel an individual queued attempt
with `cancel_agent_task`. Pausing blocks promotion until resume. An expired
follow-up never reaches the provider. A follow-up becomes `delivered` when
handed to the child and `processed` when its task completes successfully.

A stable `delivery_id` makes retries idempotent within one sender and child
runtime. Conflicting reuse fails. Optional `expires_in` is a positive duration
in seconds. The inbox persists across restarts. Deleting and recreating an
agent does not transfer its pending mail. Primary agents and human recipients
use their existing transport.

`get_agent_status` exposes the queue depth and the 20 most recent receipts
under `messaging`, including before the first task. An `accepted` message is
waiting for the recipient. A message or steer becomes `delivered` after its session
is saved, then `processed` after the corresponding model step completes.
`rejected` and `expired` receipts include the reason. These receipts contain
no message body.

Each terminal child task records one completion notice for the owning parent
turn and session. The parent can see the outcome and evidence reference on
its next step. Notifications do not start new model turns and cannot be
delivered to a later parent attempt.

`delegate` uses the same inbox. A second background delegation to a busy
child returns `agent_busy`. Use `send_message` with `mode: "follow_up"`
to queue it instead. Repeating the same `delivery_id` returns the existing
attempt, including after a wait timeout.

`wait_for_agents` accepts either `ids` for agents or `task_ids` for exact
attempts. An agent selection binds to the turn running when the wait starts.
The `aggregation` groups successful, partial, failed, cancelled, running and
unavailable attempts. Missing IDs remain visible. A timeout sets
`wait_timed_out` and leaves child work running. Only an explicitly supplied
`execution_timeout` on a spawn imposes a deadline after the turn starts.

A parent that starts or waits for child tasks returns a `child_aggregation`.
It groups immutable task IDs under `successful`, `partial`, `failed`,
`cancelled`, `running` and `unavailable`. A successful finish with outstanding
or unsuccessful child work becomes partial. Task mode keeps `pending_review`
and sets `finish_status` to `partial`. Events and callbacks use the same
snapshot. A parent provider failure retains its own status and includes
references to completed child evidence. Cancelling a parent cancels the work it
started. A wait on an earlier task leaves ownership with the original caller.

HTTP chat responses and WebSocket completion messages include the same
`child_aggregation`. Each child entry carries its task IDs, lifecycle, token
counts when available and an `agent-task:<task_id>` evidence reference after
settlement. Link turns with child work omit tactical action results, private
reasoning, child summaries and raw diagnostic text. A durable Link request
replays that public snapshot even if a background child has since finished.

Each turn settles as `completed`, `failed`, `aborted`, `cancelled`,
`timed_out` or `unknown`. A disconnected attempt with no authoritative
outcome reports `lifecycle: outcome_uncertain` and is never retried implicitly.
The result summary is bounded to 1,400 characters. To page through the
assistant's full answer, use `get_agent_status` with the receipt's `task_id`
and `include_result: true`. Pass each `next_offset` as `result_offset` until
it is null. The original assignment and raw result remain private in the
workspace database.

### Link child progress

Link can observe a durable chat with `POST /api/v1/link/child-events`. Use
the dedicated Link credential and resend the original chat JSON in the
request body. The server checks the complete request fingerprint against
the original accepted receipt, including tenant, run, session and message
identity. Missing receipts, mismatches and foreign cursors return HTTP 404.
Observation never starts, retries or cancels work.

The server sends a bounded SSE stream of `task.child.*` events. The phases
are `announced`, `queued`, `running`, `waiting` for descendants, `checkpoint`
on returning from a wait, and either `terminal` or `uncertain`. Each event
identifies the provider execution, immediate parent execution and immutable
child task. A provider execution identifies the admitted turn, which can
have multiple provider attempts. Settlement includes the public outcome and
evidence reference. The feed contains no assignments, answers, tool calls,
provider bodies or reasoning.

Send the last received SSE ID as `Last-Event-ID` for exclusive replay.
Reconnect after the stream's 25-second observation window while work is
outstanding. Use `?follow=false` to read available events without waiting.
A closed connection carries no execution status. Use the child settlement
event or the original chat receipt to determine the outcome.

### Diagnostics

`get_agent_status` without a selector includes the root executor's live
`stats.scheduler` counts and cumulative `stats.metrics`. These count actual
provider attempts, disconnects and retries, observed token and tool output
totals, child settlements, and incomplete parent snapshots. A retry counts
only when the provider attempt starts. Counters reset with the executor.
Child tool arguments and answers are omitted from diagnostic previews and
automatic search indexing. Use the local evidence controls for intentional
inspection.

### Verifying provider behavior

Run the offline matrix with `uv run pytest -q tests/multi/test_responses_tree.py
tests/multi/test_child_live.py`. It drives the real Engine and child sessions
through scripted provider responses. The offline checks block network connections.
They cover nested waits, concurrent siblings, cancellation, disconnects, retry
counts, crash recovery, and retrieval of a private result after a parent failure.

For an optional paid smoke test, select a single route below and supply the
model and credential as environment variables in the test process. The suite
ignores stored credentials and standard API keys. Each enabled route sends
one fixed, tool-free prompt with retries disabled and a 256-token output limit.

| Route | Enable | Model | Credential |
| --- | --- | --- | --- |
| Codex OAuth | `PENGUIN_LIVE_CHILD_CODEX=1` | `PENGUIN_LIVE_CHILD_CODEX_MODEL` | `PENGUIN_LIVE_CHILD_CODEX_TOKEN` |
| OpenRouter | `PENGUIN_LIVE_CHILD_OPENROUTER=1` | `PENGUIN_LIVE_CHILD_OPENROUTER_MODEL` | `PENGUIN_LIVE_CHILD_OPENROUTER_TOKEN` |

Codex accepts an optional `PENGUIN_LIVE_CHILD_CODEX_ACCOUNT_ID`. Use a current
access token. The test never refreshes it. Keep credentials out of shell history.
Run `uv run pytest -m live -q tests/multi/test_child_live.py` to test enabled
routes. Each unselected route skips.

### Local conversation pages

`conversation_open` pages raw persisted message indices, including tool,
assistant, user, and system records. `total_messages`, `message_start`, and
`next_message_start` refer to that same index space. This preserves indices from
`conversation_search` even when an entire page consists of tool results. Text
is bounded and may be truncated. Internal records show only their position and
a redaction marker. Local operators can inspect the latest saved snapshot of
an active child. Detached children do not inherit this archive access.
See [previous conversation lookup](../system/memory-system.md#finding-a-previous-conversation)
for date filters, role filters and centered pages.
