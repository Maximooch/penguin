# API server

Start the server from a Penguin checkout with a configured model.

```bash
uv run penguin-web --host 127.0.0.1 --port 9000
```

Open [the local API explorer](http://127.0.0.1:9000/api/docs) or browse the
[generated operation index](http_routes.md) for the complete default route
list. The [request examples](example_requests.md) use a loopback server
and an API key. For in-process use, see the
[Python API](../usage/python_api_reference.md).

## Connect to the running server

1. Ask `GET /api/v1/health` for the `ready` field. HTTP 200 with
   `status: starting` means the process is listening while the runtime loads.
   Wait for `ready: true`. During startup, protected requests can return 503
   with `Retry-After: 1` and WebSockets can close with code 1013. A failed
   initialization returns 503 and requires a restart after correcting the cause.
2. For a browser on the same machine, open the local authorization link
   printed by `penguin-web`. The browser exchanges its startup token or a
   configured key at `POST /api/v1/auth/session` and receives a signed cookie.
   Use `POST /api/v1/auth/logout` to clear it. Protect the printed link.
3. For an API client, set `PENGUIN_API_KEYS` in the server process and
   send a configured key as `X-API-Key`. A deployment with JWT verification
   can also accept `Authorization: Bearer` tokens. Authenticate WebSockets
   during the handshake. Keep credentials out of URLs and project files.
4. Read `/openapi.json` on the running server for concrete field types,
   validation constraints and configured integrations. The default app has
   public documentation at `/api/docs` and `/api/redoc`. Hosted mode
   (`PENGUIN_TOOL_ENVIRONMENT=hosted`) turns off all three schema and
   documentation endpoints. Optional routes such as the MCP HTTP server
   are registered during runtime startup.

Authentication is on by default. It controls access to the service. Tool
permissions and approval decisions are checked separately. Some operations
share runtime state. Use a dedicated runtime and operating-system identity
for each mutually untrusted workspace. See the
[web deployment guide](../usage/web_interface.md) for bind, CORS and log settings.

## Choose the operation

| Goal | Operation | Client behavior |
| --- | --- | --- |
| Start a chat turn | `POST /api/v1/chat/message` | Send `text`. Use `streaming: false` for a single response. Inspect `status` for provider errors. |
| Watch a live turn | WebSocket `/api/v1/chat/stream` | Wait for `complete` or `error`. A `provider.retry` event is provisional. |
| Resume a conversation | `GET /api/v1/conversations/{conversation_id}/history` | Use the saved conversation ID. The envelope contains `conversation_id` and `messages`. |
| Inspect an agent | `GET /api/v1/agents/{agent_id}/sessions` and `GET /api/v1/agents/{agent_id}/history` | Read the session list separately from the agent history. Use the conversation history operation for one saved session. |
| Track events | `GET /api/v1/events/sse` | Save the event ID. Reconnect with `Last-Event-ID` and the same filters. Refresh the affected state on `server.replay_gap`. |
| Create a project | `POST /api/v1/projects` | Supply a name. Use `/api/v1/projects/init` to initialize a project from a source. |
| Execute a saved task | `POST /api/v1/tasks/{task_id}/execute` | Use the stored ID. The `/start` operation only changes task state. |
| Answer a waiting task | `POST /api/v1/tasks/{task_id}/clarification/resume` | Use the original project, session, agent and credential. Keep the returned question ID. |
| Inspect prompt settings | `GET /api/v1/session/{session_id}/prompt` | Supply the matching identity. Use the returned revision when applying changes. |

A dropped connection does not prove that work stopped. Check the saved
task, run or receipt before resubmitting a change. See
[task management](../usage/task_management.md),
[prompt controls](../usage/prompt_controls.md) and
[runtime events](../system/runtime-events.md) for client examples.

## Session ownership of replies

Approve once with `POST /api/v1/permission/{request_id}/reply` and
`{"reply":"once","session_id":"…"}`. To refuse, send `"reply":"reject"`.
The native endpoints are `POST /api/v1/approvals/{request_id}/approve`
and `POST /api/v1/approvals/{request_id}/deny`. Refresh the pending list
with `GET /api/v1/permission` after reconnecting. Watch `permission.asked`
and `permission.replied` on the authenticated event stream.

Use the credential that raised the prompt. Authentication scopes pending
requests, approval details, approval events, remembered grants and local
full-access settings. Browser sessions inherit their original API key or
startup token. **Sign in once after upgrading** to replace cookies that lack
a verified credential binding. Removing the source credential from the active
configuration invalidates its cookie. A rotated bearer token has a new scope.
Clients sharing a credential also share an approval identity. Disabling web
authentication places ordinary local callers in one shared scope.

Set `PENGUIN_SESSION_SECRET` in the server process for deployments with
multiple workers or persistent browser cookies. Otherwise Penguin uses
`PENGUIN_JWT_SECRET` when configured. Without either secret, cookies expire
on process restart. Sign in again with the same API key to reach that
credential's saved records. A generated startup token changes at restart.

The fallback identity key lives in `private/credential-owner.key` beside
the user configuration. Protect the profile with user-only access. This file
contains random bytes and cannot sign a login. Keep the identity key with
private backups of the corresponding records. Losing or rotating the key,
changing the configured signing secret or switching credentials changes
which records are visible. Damaged or redirected key storage blocks access.
Pending approvals and in-memory grants still expire with the process.
Set web authentication, signing and service credentials in the server
environment. Penguin ignores these settings in automatically loaded `.env`
files.

Send the session ID as `session_id`, `sessionID` or the
`X-Penguin-Session-Id` header. All supplied non-empty values must agree.
The same rules apply on all three reply endpoints.

| HTTP status | Meaning |
| --- | --- |
| `400` | Invalid decision, missing pattern or missing required session |
| `403` | Conflicting session claims or a session different from the prompt |
| `404` | Unknown request or a request owned by another credential |
| `409` | A retained request has already been resolved or expired |

Set `PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION=true` to reject missing IDs on
session-bound prompts. The compatibility default still accepts an omitted ID
from the same owner. Switching the default waits for confirmation that Link
sends a session ID on every reply. The dedicated Link execution credential
cannot resolve interactive approvals. Delegated Link executions are isolated
from one another and from local clients, even when general web auth is off.

## Runtime configuration management

Read `GET /api/v1/system/config` before changing shared server settings.
The following operations take a JSON object containing a `path` field.

| POST path | Value of `path` |
| --- | --- |
| `/api/v1/system/config/project-root` | Absolute path of the project directory |
| `/api/v1/system/config/workspace-root` | Absolute path of the data workspace |
| `/api/v1/system/config/execution-mode` | `project` or `workspace` |

Confirm the returned `active_root`. Changing a root affects other users of
the runtime and does not grant access to protected paths. The LLM settings
have a separate `GET` and `POST` at `/api/v1/system/config/llm`.
Treat routing, provider and billing changes as administrator operations.
See [RuntimeConfig](runtime_config.md) for configuration precedence.

## Link integration

Use a distinct `LINK_API_KEY` for the dedicated service. It has a restricted
set of methods and paths. Start with `GET /api/v1/link/capabilities`.

- A Link turn referencing a saved ID normally requires an existing session.
  Ordinary clients can request the same check with `require_existing_session`.
- A durable Link turn requires an execution descriptor, `session_id` and
  `client_message_id`. Reuse the exact payload to reconcile an ambiguous
  submission. Query `GET /api/v1/link/chat-request` with both IDs. An accepted
  receipt may still be running. After a confirmed owner crash, `interrupted`
  means the effect is unknown. Verify external effects before starting new work.
- Use `GET /api/v1/link/session/{session_id}/export` and the matching
  `PUT /api/v1/link/session/{session_id}/import` for a native session tree.
  Imports accept JSON or one gzip member with `Content-Encoding: gzip`.
  The wire and decoded sizes are bounded. A conflicting snapshot returns 409.
  Link must establish tenant ownership, protect the snapshot at rest and
  authorize restoration on the destination runtime.
- `POST /api/v1/link/child-events` streams progress for the accepted request.
  Reuse its request body and the event cursor to reconnect.

## GitHub webhooks

### POST `/api/v1/integrations/github/webhook`

The endpoint requires `GITHUB_WEBHOOK_SECRET`, a valid SHA-256 signature over
the exact request bytes, and `X-GitHub-Delivery`. Set `GITHUB_REPOSITORY` to
one owner and repository before enabling commands. Optional installation and
numeric repository restrictions are described in the
[GitHub configuration guide](../usage/github_contributions.md#webhook-commands).

Only a new human `issue_comment` starting with `@Penguin` or an explicitly
enabled review of a new pull request head can request work. Other signed events
are acknowledged without running commands. Pending commands are checked against
current GitHub permissions before any model call and again before posting.

| HTTP status | Meaning |
| --- | --- |
| 200 | Ping or ignored event |
| 202 | Durable admission, with authorization and execution pending |
| 400 / 401 / 403 | Invalid body or ID, signature failure, or wrong repository or actor |
| 409 | The delivery or underlying comment or revision was already admitted |
| 413 | Request exceeds the 2 MiB limit |
| 503 | No active worker, admission capacity exhausted, or storage unavailable |

A failed admission leaves the event available for redelivery. An admitted command
has a durable identity across restarts. The worker does not retry an ambiguous
write by sending a second comment.

## Maintaining the reference

Run `uv run scripts/generate_http_reference.py` after changing a route.
Run it with `--check` to detect drift. It creates an application in a child
process with a temporary user profile, skips the runtime lifespan and reads
the OpenAPI document. The WebSocket list comes from the registered routers.
The generated index omits request defaults and examples. Use the running
server's schema to inspect the precise request contract.
