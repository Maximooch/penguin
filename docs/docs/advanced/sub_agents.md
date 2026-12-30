---
sidebar_position: 8
---

# Sub-Agent Delegation

Sub-agents let a primary Penguin agent break large objectives into delegated tasks that can run with scoped permissions, tailored prompts, and isolated execution state.

## Delegation Model

1. **Primary agent** receives a user instruction and determines that a supporting workflow is needed.
2. **Sub-agent spawn** happens through the Engine/conversation lifecycle. Each sub-agent inherits the parent's system prompt, tools, and conversation metadata unless explicitly overridden.
3. **Scoped execution** ensures the sub-agent can only act within its delegated objective. Results are streamed back to the parent for evaluation.
4. **Merge and respond**: The parent agent inspects the sub-agent's output (and optional partial checkpoints) and incorporates it into the final reply.

## Use Cases

- Running long-lived analysis in parallel with a main dialogue
- Executing read-only audits before the primary agent performs mutating actions
- Enlisting specialized prompts (security reviewer, documentation writer) without swapping personas for the entire session

## Capabilities

### Shared Context

The parent controls session and context sharing. With `context_policy="task"`,
set both `share_session=False` and `share_context_window=False`. Give each
child its own task and identify the files it should read. Its effective
permissions and tool list determine what it can access.

### Scoped State

- **Checkpoints**: Sub-agents can create checkpoints tagged with their identifier. Parents can choose to adopt or discard them.
- **Tokens and budgets**: Each sub-agent run maintains its own token accounting, allowing strict budgeting without impacting the parent run.
- **Streaming callbacks**: Streaming output from sub-agents is surfaced through the same event bus so UIs can display incremental progress.

## Working with Sub-Agents

### Python API

```python
import asyncio

from penguin.api_client import ChatOptions, PenguinClient


async def research_and_write(prompt: str) -> str:
    async with PenguinClient() as client:
        parent_id = "primary"
        researcher_id = "research"

        # Ensure a base conversation for the parent agent
        cm = client.core.conversation_manager
        cm.create_agent_conversation(parent_id)

        # Create a sub-agent that inherits the parent's context window budget
        cm.create_sub_agent(
            researcher_id,
            parent_agent_id=parent_id,
            shared_context_window_max_tokens=512,
        )

        # Let the researcher gather information
        research_notes = await client.chat(
            prompt,
            options=ChatOptions(agent_id=researcher_id),
        )

        # Feed the findings back to the primary agent for synthesis
        return await client.chat(
            f"Summarize and refine: {research_notes}",
            options=ChatOptions(agent_id=parent_id),
        )


asyncio.run(research_and_write("Compile highlights from the latest changelog."))
```

Under the hood the conversation manager clones the parent's system and context state, optionally clamping context-window budgets so the delegated run cannot exceed agreed limits. `PenguinCore.register_agent` remains available as an explicit compatibility shim, but new code should prefer conversation-centered helpers and client/CLI agent APIs rather than depending on a core-owned registry.

Define reusable personas under `agents` in your configuration. The
[recommended teams](../recommended-models.md#multi-agent-teams) include
`researcher` and `reviewer`. Each persona's `model.id` selects an entry in
`model_configs`. Passing a different `model_config_id` when creating a
child overrides the persona's model selection.

The CLI exposes these persona presets via `penguin agent personas`, and you can register or update agents with `penguin agent spawn` / `penguin agent set-persona`. The TUI mirrors the same affordances through `/agent …` commands so multi-agent rosters stay visible while you experiment.

### ActionXML (Agents-as-Tools)

Sub-agents can also be managed directly from model output using ActionXML tags:

- `<spawn_sub_agent>{...}</spawn_sub_agent>` – create a child (defaults to isolated session/CW). Supports `id`, `parent`, `persona`, `system_prompt`, `share_session`, `share_context_window`, `shared_context_window_max_tokens`, `model_config_id` or `model_overrides`, `default_tools`, and an optional `initial_prompt`.
- `<pause_sub_agent>{"id":"child"}</pause_sub_agent>` closes admission while current work finishes.
- `<resume_sub_agent>{"id":"child"}</resume_sub_agent>` allows new assignments.
- `<cancel_agent_task>{"task_id":"..."}</cancel_agent_task>` targets a specific attempt.
- `<restart_agent_task>{"task_id":"..."}</restart_agent_task>` reruns the assignment as a new attempt. Check for side effects first.
- `<delete_sub_agent>{"id":"child"}</delete_sub_agent>` retires an idle leaf and preserves its history.
- `stop_sub_agent` is a deprecated alias for pause plus cancellation.
- `<delegate>{"parent": "default", "child": "child", "content": "…", "channel": "dev-room"}</delegate>` – send a message to a child and record a delegation event (includes `channel`).

See `penguin/prompt_actions.py` for the full syntax and examples.

### CLI Quick Reference

- List agents:
  - `penguin agent list` (table)
  - `penguin agent list --json` (script-friendly)
- Spawn sub-agent:
  - `penguin agent spawn child --parent default --isolate-session --isolate-context --persona researcher`
- Pause/Resume:
  - `penguin agent pause child`
  - `penguin agent resume child`
- Inspect, cancel and retire a child
  - `penguin agent tree --json`
  - `penguin agent status child --json`
  - `penguin agent tasks --agent child --watch`
  - `penguin agent cancel "$TASK_ID"`
  - `penguin agent delete child`
  - See [child agent administration](../usage/cli_commands.md#child-agent-administration)
    for workspace, root selection and cancellation semantics.
- REST convenience:
  - `POST /api/v1/agents` to spawn (parent optional)
  - `POST /api/v1/agents/{id}/delegate` to route work with channel metadata
  - `PATCH /api/v1/agents/{id}` with `{ "paused": true|false }`

### Live Script Example

This opt-in demo submits two potentially billable research tasks. Configure a
[team](../recommended-models.md#multi-agent-teams), check the selected models
and permissions, and run it only if you intend to make live provider calls.

```bash
uv run scripts/phaseD_live_sub_agent_demo.py --live
```

The script uses `researcher` or an existing `research` persona. Set
`PENGUIN_MODEL_ID` to an exact `model_configs` key to override its model.
Each child has an isolated session and can run up to three iterations.
Setting `PENGUIN_PHASED_DUMP` saves visible text dialogue to that file.
Treat the resulting export as private.

## Message Flow & Ordering

- **Execution path**: Foreground and background child prompts run directly in the
  child session. MessageBus delivery is a separate point-to-point facility and
  reports failure when no recipient handler exists.
- **Event-driven background work**: Background delegates emit stream, action,
  and lifecycle events while their executor-owned task is active. Foreground
  delegates return the completed child result directly to the spawning tool.
- **Ordering guarantees**: Each child turn preserves its own tool/event order.
  Concurrent children may interleave, so use session, request, and agent IDs to
  correlate events.
- **Result merging**: Parents typically read the delegate’s conversation history or listen on the shared channel to decide how to respond. For deterministic handoffs, write shared artifacts (e.g., `context/TASK_CHARTER.md`) so every participant reads the same source of truth before continuing.
- **Synchronous needs**: When a parent must wait for a specific completion signal, have the delegate post a sentinel message (e.g., `status=ready`) or update the shared charter/status file—parents can watch for that condition before proceeding.

### Disabling Subagents Per Request

Chat requests can set `subagents_enabled: false`. Penguin then omits every
subagent schema from provider-native tools and denies native or ActionXML
subagent dispatch before it can create sessions, metadata, or background tasks.
Omitting the field preserves the existing enabled behavior.

### REST and WebSocket

Today, REST and WebSocket interfaces expose the `agent_id` routing parameter. Sub-agent orchestration occurs through the core APIs shown above; API-level payloads for sub-agent creation are on the roadmap and will follow the same intent-but be explicit about that being future work.

## Best Practices

- **Keep scopes tight**: Sub-agents should have a singular, well-defined objective. Broad scopes reduce determinism.
- **Budget tokens**: Supply explicit limits when spawning analysis-heavy sub-agents to avoid runaway costs.
- **Audit results**: Treat sub-agent output as suggestions; validate before enacting irreversible changes.
- **Instrument**: Include sub-agent identifiers in your telemetry so you can monitor success rates and latency.

## Roadmap

- First-class CLI commands for configuring sub-agent templates
- Adaptive delegation heuristics that decide when to spawn sub-agents automatically
- Fine-grained permission profiles per sub-agent (read-only vs. write access)
- Visualizations in the web UI showing delegation trees and progress

Need to coordinate multiple top-level personas instead? Check out [Multi-Agent Orchestration](multi_agents.md).
