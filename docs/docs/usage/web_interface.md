# Web interface and API server

Penguin uses a FastAPI server for chat, projects, tasks, streaming, uploads
and integration routes. The terminal UI connects to this same server.
See the [API server guide](../api_reference/api_server.md) for client
behavior and the [generated reference](../api_reference/http_routes.md)
for paths, methods and declared inputs.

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

## Access controls

Penguin requires authentication by default, including during protected
WebSocket handshakes. API keys in a query string are ignored. Set an
explicit CORS allowlist for deployments. CORS only limits browser access.

### Public routes

The default server serves the static web UI, browser login and logout,
`/api/v1/health`, `/api/docs`, `/api/redoc` and `/openapi.json` without
a general API key. Hosted mode disables the schema and interactive API
documentation. Public UI files still call protected APIs to read data.

`PENGUIN_PUBLIC_ENDPOINTS` adds exceptions to the HTTP authentication
middleware. Use exact paths. A trailing slash except for `/`
makes an exception apply to an entire path prefix. A webhook still checks
its own signature even when its path is public.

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

Configure authentication in the server process. Keep general API keys,
the dedicated Link key and the A2A key distinct. A client can send
`X-API-Key` with a key listed in `PENGUIN_API_KEYS`, or a signed bearer
token when JWT verification is configured. `X-Link-API-Key` is a supported
header spelling. The dedicated `LINK_API_KEY` is limited to specific
service operations. It cannot approve a local permission request.

With the default local bootstrap, open the authorization link printed by
`penguin-web` once. Treat it as a secret. Browser clients can use the
resulting cookie on same-origin HTTP and WebSocket connections. Sign in
again after a restart when the signing key or startup token has changed.
Use a dedicated key for a headless client. See
[authenticated examples](../api_reference/example_requests.md).

### WebSocket tickets

After signing in, a browser can request a single upgrade using
`POST /api/v1/auth/ws-ticket`. Send a JSON body such as
`{"path":"/api/v1/chat/stream"}`. Other targets are `/api/v1/tasks/stream`,
`/api/v1/events/ws`, `/api/v1/ws/messages` and `/api/v1/ws/telemetry`.
Add query parameters such as a telemetry interval only to the socket URL.
Telemetry accepts an `interval` in seconds, bounded to 0.5–60. Missing,
invalid and non-finite values use two seconds.
Send the returned ticket in the WebSocket subprotocol offer. The
[browser example](api_usage.md#streaming-responses) shows the exchange.

Use HTTPS outside loopback. Match the browser origin, including the port.
Keep API keys and tickets out of URLs, browser storage and logs. Configure
proxies to preserve the original host, trusted scheme and WebSocket upgrade
headers, and to redact `Sec-WebSocket-Protocol` from request logs.

Tickets expire after at most 30 seconds and cannot be reused. A ticket
issued from a cookie requires a matching cookie on upgrade. Workers on
one host share a private receipt database in their Penguin configuration
directory. They need the same credential settings. Configure a common
`PENGUIN_SESSION_SECRET` for browser cookies or keep the browser on one
worker. Across separate hosts, direct ticket issuance and the subsequent
upgrade to the same host.

Cookie and API header handshakes remain supported. Existing clients can
continue using them. When web authentication is explicitly disabled the
ticket route returns HTTP 401 with `X-Penguin-Auth: disabled`. A client can
then connect without credentials. Treat every other denial as an error.

### Projects and tasks

The project launcher can stop when no work is ready. An operation that
returns `waiting_input` still needs a response. Submit the answer to
`POST /api/v1/tasks/{task_id}/clarification/resume` using the original
task and caller scope. Read [task management](task_management.md) for
project budgets, attempt limits and verification gates.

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

### Reconnecting

After reconnecting, query saved state before repeating a launch. For
approval prompts, use the same credential and session that received the
original request. See [session ownership of replies](../api_reference/api_server.md#session-ownership-of-replies).

For interactive tool questions, use the original credential to query
`GET /api/v1/question?sessionID=...` before sending a reply. Other credentials
cannot view, answer or reject the question, even in the same session. A
cancelled turn closes its pending question. Questions live in the running
backend's memory. After a restart, the event log cannot restore their contents
or accept an answer. With authentication disabled, local clients share one
anonymous identity.

The permission audit endpoints also show only the current credential's
checks. Recent rows share a bounded buffer. Per-credential counters reset
on restart or when the number of active credentials exceeds the audit buffer
capacity and that credential is the least recently used. The local operator's
audit file and CLI still cover the entire runtime.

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

### Tool execution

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

### Runtime events and SSE replay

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

## Network binding

Keep the default loopback bind for local work. Penguin rejects a non-local
bind when authentication is disabled unless an explicit insecure override
is present. Do not use that override on a reachable network. Supply TLS,
access control, quotas and request limits at the service boundary before
making any route reachable from another machine.

Penguin ignores forwarding headers by default. Behind a reverse proxy,
set `FORWARDED_ALLOW_IPS` in the server process to a comma-separated
list of **trusted proxy addresses** or CIDRs, for example `192.0.2.4,::1`.
Wildcard and `/0` networks are rejected. Restrict access to those proxies.
Have the proxy discard inbound forwarded headers before writing the verified
client address and scheme. A proxy sharing loopback with untrusted local
clients cannot establish that boundary by address alone. If you supply your
own ASGI server, configure the same trust boundary there.

## Request limits

Set these integer values in the service environment before startup.
Zero disables a window. Invalid values, including negatives and values over
one billion, stop startup. Existing installations should review browser,
TUI, automation and webhook traffic before enabling the optional windows.

| Setting | Default | What shares a window |
| --- | ---: | --- |
| `PENGUIN_WEB_RATE_AUTH_PER_MINUTE` | 60 | Failed HTTP, browser sign-in and WebSocket credentials per peer |
| `PENGUIN_WEB_RATE_USER_PER_MINUTE` | 0 | All metered requests by a caller in a minute |
| `PENGUIN_WEB_RATE_ROUTE_PER_MINUTE` | 0 | One caller, method and route template in a minute |
| `PENGUIN_WEB_QUOTA_USER_PER_DAY` | 0 | All metered requests by a caller in a day |
| `PENGUIN_WEB_QUOTA_ROUTE_PER_DAY` | 0 | One caller, method and route template in a day |

Windows reset at UTC minute boundaries or midnight. Reaching any limit
rejects the request without spending another allowance. Different path IDs
and query values share a route template. API keys share their allowance with
their browser cookies, JWTs with the same issuer and subject share one, and
each service credential gets one. Public or auth-disabled requests share
the client IP. The UI shell, static assets, health check, sign-in and logout
are exempt from content limits. Invalid sign-ins still count as failures.
See [client handling](api_usage.md#rate-limiting) for streams and retries.

The failed-credential limit changes how Penguin responds to further failures.
Valid credentials still work behind a busy shared proxy. Penguin must verify
each credential to distinguish those calls. Use strong random keys and
enforce a hard traffic limit at the gateway, including for login, large
uploads, repeated connection attempts and long-lived streams.

Workers using one user profile share a private SQLite counter store. The
store retains up to 100,000 active counters and prunes expired entries on
the next metered request. It records hashed bucket identifiers, counts and
reset times. If several hosts must share budgets, follow the
[Redis setup and webhook cutover](github_contributions.md#shared-replay-protection).
Use Redis 7 or later with scripting, `TIME`, `GET` and `SET` including `EXAT`.
The deployment scope, authorization secrets and window settings must agree
across hosts. Redis sets expirations using its own clock. Store failures block
metered requests. Changing stores, deployment scope or identity secrets can
reset budgets. Schedule such changes at a UTC window boundary or enforce
the remaining allowance at the gateway.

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

Use a dedicated storage service for non-image uploads.

---

## GitHub webhooks

GitHub signs its deliveries but does not send a Penguin API key. Configure
`GITHUB_WEBHOOK_SECRET` and `GITHUB_REPOSITORY` in the server environment.
Expose only the webhook path through a trusted gateway, or have the gateway
add authentication. Forward the original bytes and signature headers intact.

```bash
PENGUIN_AUTH_ENABLED=true \
PENGUIN_PUBLIC_ENDPOINTS=/api/v1/integrations/github/webhook \
  uv run penguin-web --host 127.0.0.1 --port 9000
```

A durable SQLite queue deduplicates deliveries and operations across
restarts using the same local store. Independent hosts can opt in to
[shared Redis admission](github_contributions.md#shared-replay-protection).
Use a single ingress and one local store until that cutover is complete.
A `202` response confirms admission only. See
[webhook commands](github_contributions.md#webhook-commands)
for signature, collaborator, worker and repository restrictions.

### TUI against a running development server

```bash
HOST=127.0.0.1 PORT=8080 uv run penguin-web
uv run penguin --url http://127.0.0.1:8080 --no-web-autostart
```

Use a non-reserved alternate port such as `8080` or `9010` when another Penguin
backend is already using the default `9000` port.

---

## Deployment limits

- HTTP and tool authorization do not isolate multiple untrusted tenants
  sharing an operating-system account or browser profile.
- Test gateway limits with long-lived event streams and authenticated upgrades.
- A server restart can invalidate browser logins and in-memory grants.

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
