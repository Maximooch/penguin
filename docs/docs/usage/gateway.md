# Run the Penguin daemon

Run the daemon from a trusted project when you want conversations, schedules,
and the dashboard to share one running Penguin instance. The supervisor holds a
single-instance lock and starts the existing FastAPI application in a worker.
The listener is restricted to loopback. Plain `penguin` still launches the TUI.

## Start and connect

```bash
penguin daemon start
penguin daemon status --json
penguin daemon dashboard
penguin daemon chat "Which tasks need attention?" --json
penguin daemon logs -n 30
```

The default port is `18789`. If another backend is using it, start this one with
`penguin daemon start --port 8080`. Find the actual address in
`penguin daemon status`. You can start without a model to inspect the dashboard.
Configure a model and its credentials before sending prompts or scheduling work.
If a service supplies `PENGUIN_DEFAULT_PROVIDER` and `PENGUIN_DEFAULT_MODEL`,
Penguin uses them even before you create the first project configuration file.
For a source checkout, prefix commands with `uv run --locked`. When using MCP,
keep `--extra mcp` on each `uv run` invocation that manages this environment.

Save the `session_id` from a JSON response. The following commands connect to
the same running daemon. Replace `SESSION_ID` with the returned value.

```bash
penguin --daemon -p "Continue the review" --resume SESSION_ID --output-format json
penguin daemon chat --resume SESSION_ID
penguin daemon chat "Check the plan" --agent qa
```

Use `/exit` to leave interactive chat. Omitting a session starts a new conversation.
A client-supplied thread name is scoped to the project, channel, and registered agent.
Use the same agent when resuming. Different clients can run concurrently. Requests
for the same session wait for one another. A disconnected client should check
the transcript before resubmitting a prompt that may have run tools.

For the TUI, pass the address shown by `penguin daemon status` explicitly.

```bash
penguin --url http://127.0.0.1:18789 --no-web-autostart
```

## Workspace and project

One supervisor owns the workspace database and private timed-goal grants.
An explicit `--workspace` selects the workspace and tool root. Use `--project`
to run against a separate checkout. Without either flag, the daemon uses the
configured workspace and runs tools in the launch project.

```bash
penguin daemon start --workspace ~/penguin_workspace --project ~/code/app
penguin daemon dashboard --workspace ~/penguin_workspace
penguin schedule --workspace ~/penguin_workspace list
penguin --daemon --workspace ~/penguin_workspace -p "Summarize today's work"
penguin daemon stop --workspace ~/penguin_workspace
```

The [timed goal supervisor](./daemon.md#timed-session-goals) and scheduler
start admitting work only after the worker is ready. A goal needs an explicit
time allowance and a private authorization. Each cron occurrence has a fresh
session and its own timeout. Adding a schedule never authorizes a timed goal.
On a configuration reload, both services pause new attempts until active work
has drained and the replacement worker is ready.

## Authentication and control dashboard

The daemon requires authentication even when development web auth is disabled.
With no configured `PENGUIN_API_KEYS`, it uses Penguin's local startup-token cache.
The CLI first checks `PENGUIN_API_KEY`, then the first nonempty key in
`PENGUIN_API_KEYS`, then the cache for the running port. If you configure
server keys, make sure the client uses one of them. Use a separate credential
for a relay. Keep credentials out of your repository and logs.

`penguin daemon dashboard` opens `/dashboard` and exchanges the local credential
for a browser session. You can also open the URL directly and enter your startup
token or API key. Only use it in a trusted browser. The sign-out button clears
the browser session cookie. The dashboard offers six views.

| View | What you can do |
| --- | --- |
| Overview | See registered agents, their current state and last activity, and available channels. |
| Sessions | Open recent conversations and read user and assistant messages. System instructions and tool internals are omitted. |
| Tasks | Inspect the ProjectManager task board by status and open the Run history for a task. |
| Schedules | Add and remove jobs, inspect run history and open available transcripts. |
| Activity | Open workspace Runs, filter for outstanding actions and checks, or watch the latest 100 live events. A slow subscriber drops older live events. |
| Configuration | Edit the project's `.penguin/config.yml` with a revision check and atomic save. |

The operator API can read prompts, transcripts and project configuration. Treat its
key as access to the local runtime. Additional `PENGUIN_PUBLIC_ENDPOINTS` overrides
are ignored by the daemon. It does not expose a public internet listener.

## Workspace instructions

Inside the project root, create the files that apply to this project.

```text
.penguin/
├── config.yml
└── workspace/
    ├── SYSTEM.md
    ├── CONTEXT.md
    ├── TOOLS.md
    ├── MEMORY.md
    └── agents/
        └── qa.md
```

| File | What to put in it |
| --- | --- |
| `SYSTEM.md` | Identity, recurring instructions, and project conventions. |
| `CONTEXT.md` | Shared facts, terminology, goals and user preferences suitable for all connected agents. |
| `TOOLS.md` | Tool choices, test commands and local environment notes. |
| `MEMORY.md` | Private notes for a direct, local main conversation with the default agent. |
| `agents/ID.md` | Final persona instructions for an existing agent. Use the exact agent ID. |

Penguin reads regular UTF-8 files up to 32 KiB each. Missing, unreadable, linked
and oversized files are skipped. The persona section comes last and can override
the shared defaults for that agent. Adding a file does not register an agent.

On each request, Penguin adds these instructions to the system messages before
the context window manager trims categories by priority and recency. This
temporary message is excluded from saved transcripts. A file change takes
effect on the next turn, including in resumed sessions.

Private memory is opt-in at the local CLI boundary. Penguin omits it from
automatic prompt assembly for webhook, MCP, scheduled and child-agent turns,
and for ordinary web and TUI requests. File access is a separate permission.
Keep secrets in a credential store. Add `.penguin/workspace/MEMORY.md` to
the project's `.gitignore` before writing any private notes.

## Schedule work

A job needs a unique name, a prompt, and one schedule. Each run starts a fresh
agent session and executes the Engine's task loop. A heartbeat is an interval
schedule with a prompt that tells the agent what to check.

```bash
penguin schedule add standup "Review unfinished tasks and report blockers" \
  --cron "0 9 * * 1-5" --offset 20 --timeout 300
penguin schedule add heartbeat "Check for overdue reviews" \
  --every 1800 --offset 15
penguin schedule list
penguin schedule runs standup
penguin schedule remove heartbeat
```

- `--cron` accepts five fields in UTC, from minutes through day of week. The
  example runs on weekdays at 09:00:20 UTC. Use the offset for deliberate staggering.
- `--every` accepts a positive number of seconds. The first run is one interval
  plus the offset after creation. The offset must be shorter than the interval.
- `--timeout` covers execution and delivery. The default is 600 seconds.
- `--agent` selects a registered agent and defaults to `default`.
- Without a destination, results go to the `human` recipient on Penguin's
  MessageBus. Inspect the recorded session for the durable transcript.
- `--channel cli` sends results to operators running `penguin daemon listen`.
  Use `penguin daemon listen --json` for one JSON object per result. The listener
  receives only jobs addressed to the CLI channel. It reconnects after a
  configuration reload and exits when the daemon stops. If no listener accepts
  the result, `delivery_status` is `failed`. The transcript remains available.
- `--session SESSION_ID` appends the result as an assistant message in an existing
  conversation without starting another model turn. Use the full stored ID.
- `--webhook OPS` posts the result to `PENGUIN_WEBHOOK_URL_OPS`, configured
  in the daemon environment before launch. Name the destination in the job and
  keep the URL local to the operator. Use HTTPS, or HTTP on loopback for testing.
  Redirects are refused.

The scheduler scopes jobs to the project path. Before executing a prompt it
reserves the occurrence, advances the next due time and writes a Run and its
first event in one transaction in `projects.db`. A failed transaction leaves
the job due. Runs of the same job never overlap. Missed ticks coalesce into
one due occurrence. Removing a schedule stops future ticks and lets an
already claimed Run finish.

If an agent ends a job with `finish_task`, Penguin keeps its review summary in
the run's conversation. A `done` result can be delivered even when the agent
sent no separate reply. A blocked or partial task records `TASK_BLOCKED` or
`TASK_PARTIAL` and leaves the summary available for inspection. Unfinished
turns, including budget and iteration limits, skip delivery.

### Inspect a scheduled Run

Open **Schedules → Run history → Inspect** on the dashboard, or run
`penguin schedule runs standup`. Each row includes a `run_id` and the separate
`session_id` for its transcript. Use the Run ID with the authenticated
[Run API](./task_management.md#run-history) or `ProjectManager.runs`. CLI
listeners and webhook recipients receive the same `run_id` on scheduled results.
Ordinary chat replies keep their existing format.

| Field | What it tells you |
| --- | --- |
| `status` | The Run journal reports `running`, `cancelling`, `succeeded`, `pending_review`, `failed`, `timed_out`, `cancelled` or `interrupted`. |
| `status_reason` and `error` | The Run's reason code and, for failed executions, its error code. |
| `delivery_status` | `not_attempted`, `pending`, `delivered`, `failed` or `unknown`. A receipt confirms acceptance by the destination adapter. |
| `delivery_error` | A separate reason code when the send failed or its outcome is uncertain. |
| `unresolved_actions` | Number of tool effects awaiting a decision. A positive count holds future occurrences of this schedule. |
| `due`, `started` and `finished` | Unix seconds for the scheduled tick, reservation and release. `finished` stays null while delivery is pending. The Run's `finished_at` records the end of execution. |

**Stop just this occurrence** with `penguin schedule cancel RUN_ID` or
**Stop run**. The request is cooperative. Check the final status because the
worker may have finished first. After execution settles, cancellation cannot
recall a message. The next tick stays scheduled.

**After a restart**, the scheduler holding the project lock closes abandoned
executions as `interrupted` and honors pending stops. It commits the completed
execution and the private result for delivery in one transaction. The new
owner can deliver a queued result without running the model again, even if
the schedule was removed. A changed webhook destination or corrupted payload
blocks the send.

If sending already began and its acknowledgement was lost, the delivery
becomes `unknown`. Penguin keeps the execution outcome and never automatically
retries that send. Check the recipient before sending again. Later ticks are
independent. An [unresolved tool action](./run_recovery.md) blocks the
schedule across restarts and even removal and recreation under the same ID.

For example, `succeeded` with `delivery_status: failed` means the worker
finished but the destination rejected the send or was unavailable. Inspect
the transcript and destination. Verify the requested work separately.
`finish_task` with `done` leaves the Run `pending_review`.

**Upgrading Phase 1 history** happens when the scheduler store opens. Stop older
daemon versions first. The upgrade preserves occurrence and session IDs, and
records a single `run.imported` observation for each retained row. Old
`completed` becomes `succeeded` with a delivered receipt. Old `delivery_failed`
becomes `succeeded` with a failed receipt. Legacy interruptions with ambiguous
delivery remain `unknown`. Importing history creates no review evidence and
starts no work.

The schedule view retains up to 100 recent occurrences per job. After each
settlement the scheduler writes a bounded JSONL mirror to
`server-logs/jobs/PROJECT_HASH/job-NAME.jsonl` beside the database. Pruning
this view leaves the Run journal intact. Prompts stay in job definitions and
model exchanges stay in conversation storage.

## Connect a webhook relay

Use a trusted local relay that authenticates the upstream service, filters senders,
and handles service-specific challenges, retries and rate limits. Set a distinct
`PENGUIN_WEBHOOK_KEY` in the daemon environment **before starting it**. The relay
can use this credential only on the webhook endpoint. A normal operator credential
also works.

```bash
curl --fail-with-body http://127.0.0.1:18789/api/v1/gateway/webhook \
  -H 'Content-Type: application/json' \
  -H "X-Penguin-Webhook-Key: $PENGUIN_WEBHOOK_KEY" \
  -d '{"text":"Check the status of this project","session_id":"team_updates"}'
```

The endpoint accepts `text`, `content`, `message` or a nested `event.text`,
including common Slack and Discord relay shapes. It rejects bot messages and
bodies larger than 256 KiB. Optional top-level `agent_id` and `session_id`
select a registered agent and relay thread. Use letters, numbers, underscores
and hyphens in thread names, starting with a letter or digit. Give unrelated
senders distinct thread names. The reply includes `text`, `agent_id` and
`session_id`. The connection stays open until the turn completes.

Webhook turns use read-only tool permissions with subagents disabled. Requests
fail when permission enforcement is unavailable. Read-only access may still
expose project information to a sender. Avoid forwarding untrusted public messages.

## Enable MCP

Install the MCP extra in the daemon environment. For example, use
`uv tool install 'penguin-ai[mcp]'` for a tool installation, or
`uv run --locked --extra mcp penguin daemon start` from this checkout.
Enable the transport in `.penguin/config.yml`.

```yaml
gateway:
  mcp: true
  concurrency: 4
```

The default is MCP off and four simultaneous jobs. The concurrency range is
1 through 16. Use a recent MCP 1.x SDK with Streamable HTTP support. If the
SDK is missing, the other channels remain available and the daemon logs a warning.

Point a trusted MCP client at `http://127.0.0.1:18789/mcp/`. Configure an
`X-API-Key` header with an operator key, using the client's secret storage.
The server exposes Penguin's existing MCP tool allowlist and `penguin_chat`.
Call `penguin_chat` with `text` and optional `agent_id` and `session_id`.
Reuse its returned ID for the next MCP turn. MCP is an operator integration.
Its tool access differs from a restricted webhook relay.

## Use the WebSocket API

Connect to `ws://127.0.0.1:18789/api/v1/gateway/rpc` with an `X-API-Key`
header or a same-origin authenticated browser session. Send one JSON-RPC 2.0
request per text frame with a string or integer `id`. The reply has the same
`id` and either `result` or `error`. The request limit is 256 KiB.

```json
{"jsonrpc":"2.0","id":1,"method":"chat","params":{"text":"Review the current task","agent_id":"default"}}
```

| Method | Parameters |
| --- | --- |
| `status` | None. Returns the project root, configuration path, agents, sessions, tasks, channels, packages, jobs and recent events. |
| `chat` | `text`, optional `agent_id` and `session_id`. Uses the local operator CLI channel. |
| `sessions.get` | `id` of a stored session. |
| `jobs.add` | `id`, `prompt`, one of `cron_expression` or `interval_seconds`, optional `agent_id`, `offset_seconds`, `timeout_seconds`, `delivery`. |
| `jobs.list` | None. `next_run` is a Unix timestamp in seconds. |
| `jobs.remove`, `jobs.runs` | `id` of the job. |
| `jobs.cancel` | `run_id` from `jobs.runs`. Returns the Run after requesting a stop within the current project. |
| `config.read` | None. Returns `text` and a `revision`. |
| `config.save` | `text` and the last read `revision`. Refresh on `STALE_CONFIG`. |
| `events.subscribe` | None. Dedicate this socket to `event` notifications after the acknowledgement. |
| `deliveries.subscribe` | None. Dedicate this socket to `delivery` notifications containing CLI job results. |

For example, a job's `delivery` can be `{"channel":"webhook","target":"OPS"}`.
Schedule changes and chat prompts are never retried by the CLI after a lost reply.

For an embedded adapter, implement `ChannelAdapter` from `penguin.gateway` with
async `start()`, `stop()` and `send(OutboundMessage) -> SendResult` methods.
Register it with `gateway.dispatcher.register(name, adapter)` before entering
the gateway lifespan. Normalize a trusted transport's input to `InboundContext`,
then await `gateway.dispatcher.request(name, request)`. Provide an inline reply
or acknowledge delivery through `SendResult`. Use `--channel NAME` or the RPC
delivery object `{"channel":"channel","target":"NAME"}` to route scheduled
results through the adapter. The dispatcher scopes sessions and publishes lifecycle
events on MessageBus. The built-in transports illustrate the integration in
`penguin/gateway/channels.py` and `penguin/web/services/gateway.py`.

## Reload and stop

Dashboard edits target only `.penguin/config.yml`. The editor rejects linked
files, likely credentials, invalid YAML, invalid gateway settings and files over
128 KiB. Keep credentials in the environment even if they pass this heuristic.
A more specific `.penguin/settings.local.yml` or `PENGUIN_CONFIG_PATH` can
override project settings. Inside a Git repository, configuration follows the
repository root. If tools use a narrower project root, workspace instructions,
job ownership and execution follow that narrower directory.

The watcher also monitors user configuration and these overrides. A stable
configuration edit requests a new worker once active turns finish. The supervisor
keeps the same endpoint and browser credentials while the worker reloads.
Clients should reconnect and refresh state. The dashboard reconnects automatically.
Environment changes and Python package changes require a daemon restart.

```bash
penguin daemon logs --follow
penguin daemon stop
```

The private workspace directory under `~/.penguin/runtime/` contains
`gateway.log`, the workspace lock and its PID record. Set `PENGUIN_DAEMON_HOME`
consistently on the server and clients to relocate the directory. Penguin also
accepts the earlier `PENGUIN_DAEMON_DIR` as a fallback parent directory.
A status check verifies the responding worker's boot identifier. A stale PID
alone cannot trigger a process kill. See [daemon operations](./daemon.md) for
user services, recovery after a crash and maintenance.

## Start at login

From a permanent install, use `penguin service install --dry-run` to review
the service files before installing. The preview and `penguin daemon unit`
use the same isolated interpreter, workspace, project and port settings.

```bash
penguin daemon unit systemd
penguin daemon unit launchd
```

Stop a standalone daemon before installing a service. On Windows use
`penguin daemon start` and `penguin daemon stop` directly.
