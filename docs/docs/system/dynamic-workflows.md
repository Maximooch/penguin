# Read-only audit workflows

Ask Penguin to plan a code review, inspect the proposed assignments and approve
one exact plan. The coordinator dispatches isolated readers, waits for independent
review or refutation, and asks a final agent to prioritize verified findings.
The report separates verified, unresolved and refuted claims. Review decisions
come from the assigned agents. Inspect the cited files before acting on a finding.

Audit workflows are off by default. They cannot modify project files, execute
commands, launch nested agents, approve a project task or change its lifecycle.
Penguin still writes the workflow records, evidence and isolated conversations
in its local workspace. Approved reads can send project content to the selected
provider.

## Enable audits

In the **user** configuration, set the following options. Penguin reads
`$XDG_CONFIG_HOME/penguin/config.yml` or `~/.config/penguin/config.yml` on Unix
and `%APPDATA%\penguin\config.yml` on Windows. Project configuration cannot
enable audits. Unknown options and invalid limits block admission.

```yaml
orchestration:
  dynamic_workflows:
    enabled: true
    auto: false
    require_approval: true
    max_agents: 8
    max_concurrent_agents: 3
    max_wall_clock_seconds: 900
    max_total_tokens: 65536
    high_risk_requires_reviewers: 2
```

Select a saved primary session whose directory matches an active project's
workspace. The audit directory must exclude Penguin's private workspace and
user configuration. Keep permission checks enabled. Each step has either no
tools or an approved subset of `read_file` and `list_files`. Synthesis receives
only the verified findings and has no tools.

## Plan and approve over HTTP

Use a local authenticated credential for every call. Anonymous requests, Link
execution credentials and A2A service credentials cannot control these audits.
The authenticated principal owns its workflow history. Use the same credential
and identity key after a restart. Treat a lost or rotated credential or identity
key as an ownership change that needs operator review. A fresh startup token
does not grant access to work approved under an older token.

Send a request like this to `POST /api/v1/workflows/dynamic/plan`. Replace
the example project and session IDs. The optional `task_id` must belong to
the same project.

```json
{
  "objective": "Review how the parser handles empty files. Cite files and lines.",
  "project_id": "project_123",
  "source_session_id": "session_456",
  "budget": {
    "max_agents": 8,
    "max_concurrent_agents": 3,
    "max_wall_clock_seconds": 900,
    "max_total_tokens": 65536
  }
}
```

Planning makes one provider request with tools disabled and an output cap of
4,096 tokens. A valid response creates a pending workflow. Review the folder,
model, provider, endpoint digest, tool lists, instructions, review coverage,
cost limits and retry counts. A configured cap below a requested budget rejects
the plan. The planning request is separate from the worker budget.

To start, send `{"plan_digest":"<digest from preview>"}` to
`POST /api/v1/workflows/{workflow_id}/approve`. The same decision can be sent
to `POST /api/v1/workflows/dynamic` with both `workflow_id` and `plan_digest`.
Sending the original planning request there creates a pending plan instead.
A changed model, endpoint, directory, source session or permission scope requires
a fresh review. A duplicate approval cannot start another worker.

The following paths are relative to `/api/v1/workflows`.

| Method and path | Result |
| --- | --- |
| `GET /dynamic` | Recent workflows for this owner |
| `GET /{workflow_id}/preview` | Recheck the scope and retrieve the approval preview |
| `GET /{workflow_id}` | Status, attempts, charges, evidence references and final report |
| `GET /{workflow_id}/artifacts` | Evidence index with provenance and content digests |
| `GET /{workflow_id}/events?after=0` | Committed events and the next cursor |
| `GET /{workflow_id}/events/stream` | Server-sent events until the workflow stops or waits |
| `POST /{workflow_id}/signal` | Pause, resume, cancel or supply feedback |

Reconnect to the stream with the most recent `Last-Event-ID`. Progress includes
IDs and statuses. The workflow database keeps structured evidence. Raw provider
replies and prompts stay out of the event stream.

A `{"signal":"pause"}` request lets in-flight steps drain and prevents further
claims. Cancellation with `{"signal":"cancel"}` stops the owned attempts.
Wait for terminal status before assuming cleanup has finished. For a paused or
waiting workflow, submit feedback with
`{"signal":"inject_feedback","payload":{"feedback":"Inspect the fallback branch."}}`.
Resume with
`{"signal":"resume","payload":{"plan_digest":"<digest from preview>"}}`.
Feedback alone cannot restart work.

## Limits and recovery

- Every attempt has a separate session, task and Run record. The plan reserves
  every approved attempt, including retries. An attempt without reliable usage
  is charged its full reservation.
- The Engine checks billed usage between provider turns. In-flight requests can
  exceed their reservation. An over-budget result cannot become evidence.
- More than five planned attempts require at least two independent verifiers
  for each discovery batch. A refutation excludes that finding from synthesis.
  An unresolved vote keeps the finding out of the verified list.
- A clean shutdown drains owned children. After a crash, reading status can
  interrupt work whose local process is confirmed dead. Completed evidence
  survives. Pending work needs an explicit resume, and an interrupted step
  requires an unused approved attempt. A pause or restart preserves the
  original deadline. If no attempts remain, review a new plan.

## Use a trusted MCP host

Enable audits as above. Launch the stdio server against the existing source
session, replacing `SESSION_ID` with its actual ID.

```sh
uv run --extra mcp python scripts/penguin_mcp_server.py --allow-runtime-tools --workflow-session SESSION_ID --allow-tool 'penguin_workflow_*' --no-resources --no-prompts
```

The [six workflow tools](../api_reference/mcp-tools.md#dynamic-audit-tools)
use the local stdio process and selected source as their operator scope. HTTP
workflow history uses a separate credential scope. Configure the host to show
MCP elicitation requests to the operator. Start, resume and feedback require
an affirmative host confirmation. The server declines these actions if the
host cannot ask, declines or times out. Tool arguments cannot substitute for
host confirmation. A host that automatically accepts prompts defeats this
human review step.
