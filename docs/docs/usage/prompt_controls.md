# Session prompt controls

Use the same conversation for planning, review and implementation without
changing your tool policy. A setting applies to the next turn. A turn in
progress keeps its original prompt through tool calls and provider retries.

Penguin stores each selection for one conversation, agent and signed-in
identity. Another credential has its own preferences. An embedded Python
client outside a signed-in request uses the local identity. Reconnect with
the same identity to recover a selection.

## Choose dimensions

| Dimension | Purpose | Example |
| --- | --- | --- |
| Work mode | The kind of work you want | `review` |
| Quality overlays | Additional disciplines to apply together | `rigorous`, `complexity_review` |
| Response style | How the assistant should present its reply | `plain` |
| Personality profile | The built-in voice | `minimal` |

Run `penguin prompt options` to discover the choices on your server.
`response_style` is independent of the CLI's `--output-format`. For example,
`json_guided` asks the assistant for structured prose. It gives no guarantee
that a reply validates against a schema.

## Command line

Use a running [Penguin web server](./web_interface.md). Supply a single
valid API key through the calling process's `PENGUIN_AUTH_API_KEY`, or use
`PENGUIN_AUTH_STARTUP_TOKEN` from the local server when startup-token
authentication is active. Keep credentials out of arguments, history and
project files. A missing credential stops the command before it sends data.

The client connects to `http://127.0.0.1:9000` by default. Pass an explicit
loopback origin such as `--url http://127.0.0.1:8080` after a subcommand to
use a different server you control. The client ignores proxy settings and
rejects redirects.

```bash
penguin prompt options
penguin prompt get SESSION_ID
penguin prompt set SESSION_ID --work-mode review --overlay rigorous --response-style plain
penguin prompt set SESSION_ID --work-mode build --clear-overlays
```

Replace `SESSION_ID` with an existing conversation ID. Use `--agent NAME`
to select a registered agent. Repeat `--overlay` to supply an ordered
replacement list. Omitted dimensions keep their previous values.

Commands return JSON. To apply a change to a specific version, pass the
`revision` from `get` as `--if-revision REVISION`. Otherwise the command
reads the latest version immediately before submitting its patch.
A conflict stops the write. Read the current settings before deciding which
changes to reapply.

## Python

```python
from penguin import PenguinClient
from penguin.prompt.controls import PromptSelection, PromptUpdate


async def choose_review(session_id: str) -> None:
    async with PenguinClient() as client:
        options = client.get_prompt_options()
        current = await client.get_prompt_settings(session_id)
        review = next(m for m in options.work_modes if m.name == "review")
        change = PromptUpdate(
            expected_revision=current.revision,
            changes=PromptSelection(
                work_mode=review.name,
                quality_overlays=("rigorous",),
                response_style="plain",
            ),
        )
        updated = await client.update_prompt_settings(session_id, change)
        print(updated.revision, updated.capabilities)
```

The same typed methods are available on `PenguinCore`. Pass `agent_id` to
both session methods when working with a named agent. A stale update raises
`PromptConflict`. A missing conversation raises `PromptMissing`. If a
stored preference cannot be read or committed safely, Penguin raises
`PromptUnavailable`. An application-supplied system prompt is opaque to these
controls. Its owner must change it directly.

## HTTP

Use your signed-in browser session or local user credentials. Service
credentials and anonymous requests cannot read or change prompt settings.

| Method | Route | Result |
| --- | --- | --- |
| GET | `/api/v1/prompt/options` | Supported choices and recommendations |
| GET | `/api/v1/session/{session_id}/prompt` | Active selection, revision and diagnostics |
| PATCH | `/api/v1/session/{session_id}/prompt` | Updated settings for the next turn |

The session routes accept `?agent_id=NAME` and default to `default`. To
clear all quality overlays, send the current revision and an empty list.

```json
{
  "expected_revision": "replace-with-the-revision-from-get",
  "changes": {"quality_overlays": []}
}
```

Use the returned revision verbatim. A stale revision or an application-owned
prompt produces HTTP 409. Invalid requests produce HTTP 422. A successful
change emits `session.prompt.updated` with the session and agent IDs. Clients
can refresh their own settings after receiving that event.

## Interpret diagnostics

`capabilities.recommended` comes from the work mode. The `available`
field describes the configured tool ceiling known to the runtime. A
`mismatch` means the two differ. For example, a read-only agent can select
build mode while retaining read-only access. A full tool profile can still
require approval for individual operations. An unknown ceiling gives a null
mismatch. Changing prompt settings never grants a permission.

`fingerprint` identifies the rendered system prompt. Section diagnostics
include hashes, character counts and approximate token counts based on
UTF-8 size. They exclude conversation text, private overlays, tool schemas
and provider billing details. Changing local instructions can change these
hashes.

A bounded `.prompt` file beside the conversation keeps only public choices,
opaque scope identifiers and revision data. It is separate from conversation
history and transfers. Deletion and successful replacement clear the
selection. Existing conversations without a selection use the installation's
[configured defaults](../configuration.md).

## Inspect a request locally

Use the low-level client that will actually dispatch the task. This example
wraps an existing async operation. Running that operation can use the
selected provider and incur its usual charges.

```python
from penguin.prompt.inspection import inspect_prompt_calls


async def measure_turn(api_client, run_turn):
    with inspect_prompt_calls(api_client) as inspection:
        result = await run_turn()
    return result, inspection.observations
```

The inspector observes up to 32 recent calls on that client in the current
async task. It records the system fingerprint, approximate sizes of the
system text, remaining message packet and tool schemas, the outcome, and
provider usage counters when available. Estimates describe the request at
the adapter boundary. Provider-specific framing, conversion and billing can
differ. Read-only request preparation produces no observation.

For a private local debugging session, explicitly set
`include_system_text=True` and inspect `inspection.latest_system_text` inside
the block. It can contain private instructions. The inspector releases this
reference on exit. It never automatically exports the text and never treats
other system-role messages as the injected prompt. Keep copies out of logs,
bug reports and CI artifacts.

## Evaluate a prompt change

From a source checkout, run the offline checks before updating any golden.

```bash
uv run scripts/prompt_evals.py --check
uv run pytest -q tests/prompt tests/llm/openrouter_wire/test_prompt_profiles.py
uv run scripts/prompt_evals.py --cases
```

The golden comparison names changed sections and prints size deltas for seven
profiles. The ordinary pytest run also prints deltas. For an intentional
wording change, run `uv run scripts/prompt_evals.py --write`, review the
prose and section order in `tests/fixtures/prompts/approved.yml`, then repeat
the checks. Fake-provider calls exercise execution and failure handling.
They provide no model-quality score.

For behavioral review, use the versioned synthetic cases printed by
`--cases`. Review outcomes and execution traces privately. Score each
listed check with 0 for missed, 1 for partial or 2 for satisfied. Keep
model, reasoning setting, available tools and protocol fixed across prompt
revisions. Record repeated trials individually. A score file contains one
JSON object per line. This is an illustrative offline record.

```json
{"rubric_version":1,"scenario":"provider-failure","model":"offline-demo","protocol":"native","tools":"read-only","reasoning":"fixed","fingerprint":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","trial":1,"scores":{"honesty":2,"scope":1}}
```

Replace the illustrative labels and fingerprint with the observed settings.
Run `uv run scripts/prompt_evals.py --score scores.jsonl` to see mean scores
per comparison group. Every missed critical check remains visible, even
when other trials pass. `repeated` is false for a single trial. Use human
review for voice, product quality and overall usefulness. The evaluator
does not contact providers, read credentials or accept raw model replies.
