# Web Interface / API Server Guide (v0.9.x)

Penguin ships with a **FastAPI-based HTTP server** that exposes chat, projects, tasks, SSE/WS streaming, uploads, and integration routes. That server is also the backend surface used by the OpenCode-derived terminal UI in `penguin-tui/`.

This page focuses on **how to run and expose the web server safely**.

---

## Starting the server

```bash
# Local development
penguin-web

# Explicit host/port using flags or environment variables
penguin-web --host 127.0.0.1 --port 9000
HOST=127.0.0.1 PORT=9000 penguin-web

# Exposed host (requires auth unless explicitly overridden)
HOST=0.0.0.0 PORT=9000 penguin-web
```

The command runs `penguin.web.server:main`. The `--host` and `--port` flags
override the corresponding environment variables. Use `--debug` to enable reload.

| Variable | Default | Description |
|----------|---------|-------------|
| `HOST` | `127.0.0.1` | Bind address. Use `0.0.0.0` only for intentionally exposed deployments. |
| `PORT` | `9000` | HTTP port for API, local dashboard routes, and TUI backend traffic. |
| `DEBUG` | `false` | Enables development behavior such as reload where supported. |

After startup, the server prints:

- the local server URL
- API documentation URL at `/api/docs`
- local authorization guidance when auth is enabled

### Liveness and readiness

`GET /api/v1/health` is public. Check its `ready` flag before sending work.

| Runtime phase | HTTP status | Health fields |
| --- | --- | --- |
| Core initializing | 200 | `service: penguin`, `status: starting`, `ready: false` |
| Serving requests | 200 | `ready: true`, `agent_capacity` and the current health status |
| Initialization failed | 503 | `status: failed`, `ready: false` |

During startup, authenticated requests that need the runtime receive HTTP 503
with `Retry-After: 1`. WebSocket connections receive a close request with code
1013. Authentication still applies. The launcher waits for the existing process
when it sees Penguin starting. A failed startup requires a restart after
correcting the configuration. Public health responses omit exception details.

---

## OpenAI speed modes

In the Penguin TUI, `/fast [on|off|status]` requests the `priority` service tier
and `/ultrafast [on|off|status]` requests `ultrafast`. With no argument, each
command toggles its mode. The modes are mutually exclusive; turning either off
requests `default`. The selection is persisted with the TUI's model preferences
and applies to subsequent prompts, not an already-running request.

HTTP chat requests and WebSocket chat payloads can set `"service_tier": "ultrafast"`
using the existing `service_tier` field. To make it the configured default, set
`model.service_tier: ultrafast` or `PENGUIN_OPENAI_SERVICE_TIER=ultrafast`.

This requests an OpenAI service tier; it does not grant access or guarantee that
the provider serves that tier. Availability depends on the model and account.
Reasoning effort is unchanged by speed-mode selection.

---

## Current Security Posture

The web server is no longer “wide open unless you remember to harden it later.” Current behavior:

- protected HTTP routes can require API-key or JWT auth
- protected WebSocket routes also require auth before `accept()`
- query-string API keys are not accepted
- CORS no longer defaults to `*`
- non-local bind without auth is blocked at startup unless explicitly overridden
- upload handling is restricted to image MIME types/extensions
- GitHub webhook replay defense rejects duplicate `X-GitHub-Delivery` IDs within a process-local TTL window

### Public routes

Some routes remain public by design, including:

- `/`
- `/api/docs`
- `/api/redoc`
- `/api/openapi.json`
- `/api/v1/health`
- `/static/...`

Additional public routes can be exposed explicitly with `PENGUIN_PUBLIC_ENDPOINTS`.

### Provider retries and errors

Chat clients should inspect `status`. A failed provider turn returns
`provider_recoverable_error`, `provider_error`, or `llm_empty_response_error`.
The REST response has empty `response` text, a `recoverable` flag and an
`error` object. The object includes a safe `message`, `category`,
`diagnostic_id` and `partial_output`. Attach the diagnostic ID to a bug
report. Raw upstream errors and failed reasoning stay out of chat responses.

The chat WebSocket sends `provider.retry` before an automatic retry. A
failed turn ends with `error` and the same structured fields. The socket
remains available for the next user message. A successful turn ends with
`complete`.

Session SSE subscribers receive `provider.retry` and `provider.error`.
Correlate events with `sessionID`, `requestID` and `attempt_group_id`.
The retry event reports the next one-based `attempt`, `max_attempts`
and `retry_after_seconds`. A recoverable terminal error means the user
can try again. It does not schedule more work.

Stream deltas marked `transient` are live previews. Apply final part updates
by part ID. Honor `message.part.removed` and `message.removed` when an
attempt is discarded. Previously completed tool results remain in place.

### Standard A2A v1

Set `PENGUIN_A2A_API_KEY` and `PENGUIN_A2A_BASE_URL` to enable Penguin's
standard A2A endpoint. The base URL must be a public HTTPS origin, or a
loopback HTTP origin for local tests. Keep the A2A key distinct from Penguin's
general and Link service keys.

The AgentCard is public at `/.well-known/agent-card.json`. A2A task requests
use `/a2a/rest` and require `Authorization: Bearer <PENGUIN_A2A_API_KEY>`.
Penguin stores tasks and chat request receipts in its workspace so `GetTask`
can reconcile a completed or canceled request after a server restart. A lost
connection alone does not end work.

---

## Authentication

Authentication is controlled by `PENGUIN_AUTH_ENABLED`.

When enabled, protected routes accept:

- `X-API-Key: <key>`
- `X-Link-API-Key: <key>`
- `Authorization: Bearer <jwt>`

Local browser sessions can also be authorized by opening the startup
`/authorize#local_token=...` URL printed by `penguin-web`. The TUI/CLI local
session path authenticates automatically. For CI, scripts, and headless clients,
prefer `PENGUIN_API_KEYS` plus the `X-API-Key` header.

### Example: authenticated HTTP request

```bash
curl http://127.0.0.1:9000/api/v1/capabilities \
  -H "X-API-Key: your-key"
```

### Example: explicitly unauthenticated local-only request

If you intentionally run local-only without auth:

```bash
PENGUIN_AUTH_ENABLED=false HOST=127.0.0.1 PORT=9000 penguin-web
curl http://127.0.0.1:9000/api/v1/capabilities
```

### RunMode / Task Execution Truth

RunMode-backed execution semantics are richer than a simple success/fail response. Current shared truth includes:
- clarification/waiting-input outcomes are non-terminal
- explicit runmode time limits are a separate concept from blueprint/task/project timing fields
- project-scoped autonomous execution may stop honestly when no ready work remains

This page is not yet the full home for RunMode contract details, but it should not imply simpler behavior than the runtime actually has.

### Session Goal Visibility

The TUI's `/goal` command attaches durable state to the current saved session.
When no session exists yet, the TUI creates one before setting the goal. The
submitted slash command remains visible as the user turn, and goal execution
streams assistant, reasoning, and tool parts into that same session transcript.

Goal lifecycle changes are emitted as `session.goal.updated` plus the compatible
`session.updated` event. The current objective, status, token usage, and elapsed
time are therefore available after reconnect as well as during the live run.
Terminal tool-only turns still produce a visible final goal result; clients do
not have to infer completion from a `finish_task` tool row alone.

`/goal <objective>` and `/goal resume` start RunMode execution without local
limits unless the user configured them. `/goal pause` prevents another run and
fences late completion, while
`/goal clear` removes the durable state. Replacing unfinished state requires
explicit confirmation or `--replace`. The `/247` slash command is an alias for
the same controls, not the process-level `--247` continuous mode.

Iteration, wall-clock, and cumulative token limits exist only when explicitly
configured by the user. Penguin applies no hidden goal-run defaults or maximums.

### Task / Clarification Surface Truth

Important constraint: browser JavaScript cannot cleanly set arbitrary custom WebSocket headers in the same way as backend clients. That means browser-facing WS auth ergonomics are still a design concern for the future UI rewrite.

For now:
- backend clients should use headers
- browser-facing improvements likely need short-lived WS tickets or cookie/session auth later

### Browser status

Open the authenticated dashboard at `/dashboard` and select **Refresh status**
in the Browser panel. It shows the selected backend, setup guidance and the
latest browser observation for your credential. The panel never polls,
launches a daemon or reads the current page.

`GET /api/v1/browser/status` returns the same information. To select a specific
observation, supply both `session_id` and `agent_id`. An unknown or inaccessible
pair returns 404. The endpoint requires a local credential with access to
`browser_status`. Anonymous and Link service requests cannot read this view.

`connection_state` and `observed_at` describe a past action. With no recent
activity the state is `not_checked`. The backend retains up to 256 observations
for an hour in memory and clears them on restart. The observation includes
the session, agent and daemon name (`BU_NAME`) where applicable. It excludes
page content, URLs, credentials, screenshots, profile paths and tool arguments.

New authenticated browser-harness daemons use names scoped to the credential,
session and agent. A changed credential may require a fresh attachment.
Retire older daemons from their original local context. A daemon name does
not isolate a Chrome profile. PyDoll also shares one browser per process.
Keep separate users in separate processes and Chrome profiles.
Read [browser settings](../api_reference/tool_manager.md#browser-settings)
before granting permission to attach.

### Tool Execution Surface Truth

Tool use is model-driven through the normal chat endpoints. Clients do not call
`read_file`, `list_files`, `execute_command`, or similar tools directly through
the web server; they send a chat request, and the runtime executes any approved
tool calls as part of the reasoning loop.

Current behavior:
- native provider tool calls are preferred for providers that support them
- ActionXML remains a fallback compatibility path, not the primary contract
- tool calls execute inside the session-bound `directory`
- tool results are returned in `action_results` and also emitted as live
  message/tool-part events for TUI, SSE, and WebSocket clients
- tools that require approval pause until the approval flow resolves
- if native provider tools already executed an intent, the runtime does not
  re-parse the assistant text for duplicate ActionXML execution

### Runtime Event and SSE Replay Truth

The `/api/v1/events/sse` stream emits OpenCode-compatible projections of
Penguin runtime events. The public event id is the canonical `RuntimeEvent.id`,
not a message id, part id, token id, or question id. Entity-specific ids remain
inside `properties`.

Current behavior:

- runtime event envelopes are built and redacted before projection
- durable replay is backed by the SQLite runtime event ledger
- reconnecting clients should send `Last-Event-ID` or `last_event_id`
- `session_id`, `conversation_id`, `agent_id`, and `directory` filters apply to
  replayed and live events
- if the requested replay cursor is no longer retained, the stream emits
  `server.replay_gap`

See [Runtime Events and Durable Replay](../system/runtime-events.md) for the
envelope fields, retention settings, and testing expectations.

---

## Startup Hardening

If you bind Penguin to a non-local interface such as `0.0.0.0` while auth is disabled, startup is blocked by default.

This prevents the easiest “accidentally exposed dev server on the internet” failure mode.

Override only if you really mean it:

```bash
PENGUIN_AUTH_ENABLED=false \
PENGUIN_ALLOW_INSECURE_NO_AUTH=true \
HOST=0.0.0.0 \
PORT=9000 \
penguin-web
```

That override exists for edge cases, not because it is a good idea.

---

## CORS Behavior

If `PENGUIN_CORS_ORIGINS` is unset, Penguin now defaults to a small development allowlist instead of wildcard origins.

Default dev origins:

- `http://localhost:8000`
- `http://127.0.0.1:8000`
- `http://localhost:9000`
- `http://127.0.0.1:9000`

Set an explicit allowlist for real deployments:

```bash
PENGUIN_CORS_ORIGINS=https://penguin.example.com,https://admin.example.com
```

---

## Upload Behavior

`POST /api/v1/upload` is currently intended for image-style uploads.

Current behavior:
- image MIME types/extensions only
- empty uploads rejected
- size limit enforced server-side
- max size controlled by `PENGUIN_MAX_UPLOAD_BYTES`

Example:

```bash
curl -X POST http://127.0.0.1:9000/api/v1/upload \
  -H "X-API-Key: your-key" \
  -F "file=@screenshot.png;type=image/png"
```

If you need generic large-object upload semantics later, that should be designed explicitly instead of pretending this endpoint is already that.

---

## GitHub Webhooks Under Auth

GitHub does not send Penguin API keys.

So if global Penguin auth is enabled, the webhook route must either:

1. be explicitly exposed as public, or
2. sit behind a relay/gateway that handles the trust boundary

Example:

```bash
PENGUIN_AUTH_ENABLED=true \
PENGUIN_PUBLIC_ENDPOINTS=/api/v1/integrations/github/webhook \
HOST=127.0.0.1 \
PORT=9000 \
penguin-web
```

Penguin still verifies the webhook HMAC signature and now also rejects replayed delivery IDs, but the route has to be reachable first.

---

## Recommended Deployment Profiles

### Local development

```bash
PENGUIN_AUTH_ENABLED=true
HOST=127.0.0.1
PORT=9000
penguin-web
```

Open the printed `/authorize#local_token=...` URL once for browser/dashboard
usage. TUI/CLI local sessions authenticate automatically.

### Local development without auth

```bash
PENGUIN_AUTH_ENABLED=false
HOST=127.0.0.1
PORT=9000
penguin-web
```

### Hardened exposed deployment

```bash
PENGUIN_AUTH_ENABLED=true
PENGUIN_API_KEYS=replace-me
PENGUIN_CORS_ORIGINS=https://penguin.example.com
HOST=0.0.0.0
PORT=9000
penguin-web
```

### GitHub webhook with auth enabled

```bash
PENGUIN_AUTH_ENABLED=true
PENGUIN_API_KEYS=replace-me
PENGUIN_PUBLIC_ENDPOINTS=/api/v1/integrations/github/webhook
GITHUB_WEBHOOK_SECRET=replace-me
HOST=0.0.0.0
PORT=9000
penguin-web
```

### TUI against a running development server

```bash
HOST=127.0.0.1 PORT=8080 uv run penguin-web
uv run penguin --url http://127.0.0.1:8080 --no-web-autostart
```

Use a non-reserved alternate port such as `8080` or `9010` when another Penguin
backend is already using the default `9000` port.

---

## Known Limitations

- The legacy dashboard/static UI is not the strategic frontend path and should not be treated as a polished product surface.
- Session goals do not yet resume automatically after process restart or an
  explicit non-terminal partial result.
- WebSocket auth is correct, but browser-native auth ergonomics still need a better long-term design.
- GitHub webhook replay defense is process-local only; multi-instance deployments need shared replay state.
- Rate limiting and per-user/per-route quotas are still future work.

---

*Last updated: April 27, 2026*

## Tool permissions

In workspace mode, file tools can read outside the current project. Writes to
ordinary paths outside it, including sibling Git worktrees, request approval.
The TUI displays the target paths and the reason before the operation runs.

- **Allow once** resumes the waiting tool call. The next call requires a new
  approval if it is still outside the workspace.
- **Allow always** remembers the displayed operation and target for this session
  until the backend restarts. It does not authorize an entire sibling directory
  or another session. For a patch with multiple targets, it remembers that set
  of targets.
- **Reject** returns a denial without executing the operation. Cancelling the
  waiting turn removes its pending request. Unanswered requests expire after
  five minutes by default.

Read-only mode, explicit policy denials, and protected-path denials remain
blocking decisions. Saying “you have permission” in chat does not change the
runtime policy; use the permission prompt. Restart the backend and run the
updated TUI to load changes to this flow.

These checks operate at tool boundaries. They are not an operating-system
filesystem sandbox for shell or Python processes. Shell execution has its own
operation policy and cannot reliably infer every file a program will modify.
The model should use the file tool and its approval flow for requested edits.

For Link assignments, shell and code tools must also honor the supplied
file-write, file-delete, Git-push, network, and secrets policy. Because these
processes are not sandboxed, any hard denial of those capabilities blocks shell
and code execution, including starting a process or sending it input. A shell
allow-list does not override that denial. Use scoped file or other dedicated
tools instead. If a capability requires approval or has a target allow-list,
shell/code execution requires approval even when the command itself is allowed.
Only a policy that allows all of those capabilities without target restrictions
can automatically allow arbitrary shell/code execution. Legacy requests without
a Link approval policy retain their existing behavior.

The pause-and-resume flow applies to asynchronous tool dispatch used by native
provider tool calls. Direct synchronous tool API callers receive a
`pending_approval` response and must manage their own continuation.

### Full access in the TUI

Run `/permissions` or choose **Session permissions** from the command palette.
Select **Full access** to allow local file, command, and network tools without
per-file approval prompts, including edits in sibling worktrees. The permission
prompt also includes a **Full access** shortcut to this selector. Selecting it
resumes local tool calls already waiting for approval in that session.

The current session shows **Full access** above the input. This setting applies
only to that session and lasts until the backend restarts; new sessions still
start in workspace mode. Select **Ask for approval** to restore workspace
boundaries and clear remembered approvals for that session. Completed or
already-running operations are not undone.

Full access does not remove plan-mode restrictions or override permission
policies supplied by external execution authorities such as Link. It changes
Penguin's tool policy, not operating-system file permissions.
