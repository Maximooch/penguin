# Model Context Protocol (MCP)

Penguin supports MCP in two directions:

1. **Penguin as an MCP host/client** — Penguin connects to external MCP servers and uses their tools.
2. **Penguin as an MCP server** — external MCP hosts connect to Penguin and use Penguin's tools/runtime surface.

MCP support is optional. Install Penguin with MCP support when you want this functionality:

```bash
uv sync --extra mcp
# or for package installs
pip install "penguin-ai[mcp]"
```

## Penguin As MCP Host / Client

Penguin can consume local STDIO MCP servers and expose their tools through Penguin's ToolManager.

Put server definitions in your user configuration. By default, Penguin
ignores all MCP servers and overrides in `.penguin/config.yml` and
`.penguin/settings.local.yml`, including the `mcpServers` and `mcp_servers`
aliases. To allow project-supplied servers across repositories, set the
appropriate flags in your **user** configuration
(`~/.config/penguin/config.yml`, or `%APPDATA%\penguin\config.yml` on Windows).

```yaml
mcp:
  trust_project_mcp: true
  trust_project_remote_mcp: false
```

Use this opt-in only when all repositories you open are trusted. Server
discovery may start a project command before any tool is called. A project
cannot opt itself in. An explicitly selected configuration file can still
define its own servers without authorizing discovery from project files.

Local project commands require `trust_project_mcp: true`. After upgrading,
project HTTP and SSE servers also require `trust_project_remote_mcp: true`.
Both flags must be literal booleans. Use HTTPS or a loopback HTTP address.
Define authenticated servers in the user file or an explicitly selected
configuration file. Project endpoints cannot provide authentication, custom
headers, query parameters or fragments. They cannot replace an operator's
server by reusing its key or declared name.

Example config shape:

```yaml
mcp:
  enabled: true
  servers:
    chrome-devtools:
      command: npx
      args:
        - -y
        - chrome-devtools-mcp@latest
        - --no-usage-statistics
        - --no-update-checks
        - --slim
      startup_timeout_sec: 60
      tool_timeout_sec: 120
```

Penguin also accepts common aliases:

```yaml
mcpServers:
  everything:
    command: npx
    args:
      - -y
      - "@modelcontextprotocol/server-everything"
```

Discovered tools use model-safe names:

```text
mcp__chrome_devtools__navigate
mcp__chrome_devtools__evaluate
mcp__everything__echo
```

### Host Smoke Script

A control-plane smoke script exercises Penguin's MCP server over real MCP stdio:

```bash
uv run --python 3.11 --extra mcp python scripts/mcp_control_plane_smoke.py
```


### Host CLI Diagnostics

Penguin includes lightweight MCP host lifecycle commands. These operate on the
configured external MCP servers and do not start or stop the Penguin web server.

```bash
uv run penguin-cli mcp status
uv run penguin-cli mcp status --refresh
uv run penguin-cli mcp refresh
uv run penguin-cli mcp reconnect chrome-devtools
uv run penguin-cli mcp close
```

Use `--json` on these commands for machine-readable diagnostics. Status payloads
include server status, transport, tool count, last error, output cap, pending
list changes, failure count and seconds until the next eligible retry.

Authenticated web clients have separate MCP connections and approval scopes.
A browser session shares the scope of the local credential used to sign in.
Explicit reconnect can reopen that caller's closed web catalog. Other users,
the CLI and negotiated ACP sessions keep their own connections. Service
credentials and delegated callers cannot inherit a local user's servers.
Each web process supports 32 distinct active or closed credential scopes.
Reaching this limit disables MCP for additional credentials until restart.
Passive status requests consume no slots. The boundary isolates connections,
while server-side accounts and files still follow the operator's configuration.

Discovery runs when Penguin needs tools. After a failure, a server is eligible
for another attempt after 1, 2, 4, 8, 16, 32 and then 60 seconds. A successful
listing resets the delay. Status reads and elapsed time alone never initiate
connections. Refresh and reconnect can force an immediate attempt. A missing
MCP SDK requires installation before discovery can succeed.

A server's `notifications/tools/list_changed` invalidates its tool list.
`notifications/resources/list_changed` and `notifications/prompts/list_changed`
invalidate only the corresponding descriptor lists. The next lookup refreshes
that list on the existing connection. A change during a lookup leaves the next
lookup pending. Healthy peers retain their tools. A failed server loses its
catalogs and open connection.
Penguin never automatically repeats a failed tool invocation. Closing a session
discards all its tools and prevents background callers from reconnecting it.

### Web host controls

Use the local API key or startup token for command-line requests. Signed
browser sessions can operate their own servers through same-origin requests.
With authentication explicitly disabled, only aggregate status is available.

| Request | Effect |
| --- | --- |
| `GET /api/v1/mcp` | Inspect the current caller's catalog without starting servers. |
| `POST /api/v1/mcp/refresh` | Rediscover tools on active servers. This can start local programs. |
| `POST /api/v1/mcp/reconnect?server_name=github` | Reconnect the named server. Omit the parameter to reconnect all. |
| `POST /api/v1/mcp/close` | Close this credential's transports. Use reconnect to reopen them. |

The older `GET /api/v1/mcp?refresh=true` request still performs a refresh and
requires the same authorization as the POST route.

Signed-in clients can listen on `GET /api/v1/events/sse` for
`mcp.tools.changed`, `mcp.resources.changed` and `mcp.prompts.changed`. Each
event carries only the configured `server` name and a `revision` for that list.
These are live invalidations for the same credential, including when filtering
the stream by chat session. Penguin combines repeated changes and leaves the
durable replay cursor untouched. On reconnect, check status again. A change
alone never fetches content or launches a program.

Python hosts can request resource or prompt descriptors using
`MCPClientManager.list_resources_sync(server_name)` and
`list_prompts_sync(server_name)`. Async hosts can await `list_resources` or
`list_prompts`. Neither operation retrieves resource bodies or renders a prompt.
Each listing has one startup timeout across all pages, up to 100 pages or
10,000 entries. Status reports per-list revisions and counts. A null count
means a current list is unavailable. Connection URLs, commands and raw
transport exceptions are omitted from status.

### Host Tool Policy And Output Caps

Per-server tool selection supports exact names and shell-style globs:

```yaml
mcp:
  enabled: true
  servers:
    github:
      command: npx
      args: [-y, "@modelcontextprotocol/server-github"]
      enabled_tools:
        - "list_*"
        - "get_*"
      disabled_tools:
        - "delete_*"
      default_tools_approval_mode: prompt
      output_token_limit: 12000
```

An empty `enabled_tools` list hides all tools. The server setting
`default_tools_approval_mode` controls additional approval checks for visible
tools. Invalid modes raise a configuration error.

| Mode | Effect |
| --- | --- |
| `auto` (default) | Follow Penguin's ordinary tool policy. |
| `approve` | Explicitly delegate approval to the ordinary policy. |
| `prompt` | Ask for fresh consent on each call, even with full access. |
| `writes` | Ask on every call except tools with a true `readOnlyHint`. Destructive hints and recognized browser tools always prompt. |
| `deny` | Exclude this server before starting discovery and reject its tools. |

MCP annotations come from the server. Choose `prompt` for servers whose
annotations you cannot verify. All external calls remain classified as
`network.post`. A read-only hint never relaxes an existing restriction. A
network host allowlist alone cannot approve an external tool, since its
arguments cannot prove which hosts it will contact.

Approval prompts show server and tool names, transport, risk, policy, argument
names and short operation labels. The original arguments go only to the
approved call. A reconnect or a changed tool definition invalidates a pending
grant. Refresh the catalog and request approval again before retrying.

`output_token_limit` caps oversized MCP tool results before they enter Penguin's
conversation/tool-result flow. This is intentionally conservative: noisy external
servers should not be able to flood the model context for free.

## Penguin As MCP Server

Connected SDK clients receive `notifications/tools/list_changed` when
`ToolManager.register_tool_spec` publishes or replaces an allowed tool.
Registration still requires a permission classification before a call can
run. Resources, resource templates and prompts registered on the running
FastMCP server send their corresponding list-change notifications. Each
connection receives changes only for lists it has requested. Request that
list again to see the current descriptors.

Resource and prompt exposure flags work independently. By default, listing
Penguin's server tools reads local schemas only and does not start external
MCP clients.

Run Penguin's MCP stdio server:

```bash
uv run --python 3.11 --extra mcp python scripts/penguin_mcp_server.py
```

Use MCP Inspector:

```bash
npx -y @modelcontextprotocol/inspector \
  --cli \
  uv -- run --python 3.11 --extra mcp python scripts/penguin_mcp_server.py \
  --method tools/list
```

### Local Streamable HTTP server

The installed launcher defaults to stdio. For single-operator file inspection,
set `PENGUIN_MCP_HTTP_TOKEN` in the launching process to a dedicated random
bearer secret of at least 32 characters. Use your secret manager to pass the
same value to the client. The server ignores values in automatically loaded
`.env` files. Keep the secret out of command lines, URLs and project settings.

```bash
uv run --extra mcp python -m penguin.integrations.mcp.serve --transport streamable-http --port 9014
```

Choose an unused port from 1024 through 65535. For this example, connect to
`http://127.0.0.1:9014/mcp` with an `Authorization: Bearer` header on every
request. Use the numeric address. The server checks the peer, host, port and
origin, rejects query parameters, and ignores forwarded headers. Stop and
restart with a new token to rotate it. Keep this endpoint local.

The HTTP catalog consists of `read_file`, `list_files`, `find_file`,
`grep_search` and `analyze_project`. Repeat `--allow-tool` with exact names
to select a smaller set. File inspection stays under the selected tool root
and excludes sensitive paths, workspace stores and linked files. Individual
file reads accept UTF-8 text up to 2 MiB. Search only covers files.
Permission checks must be enabled at startup.

HTTP uses the SDK's stateless JSON response mode. Clients should request the
catalog again when needed. There is no persistent session for catalog-change
notifications. Resources, prompts, remote tools, project management, runtime
actions and checkpoint restore are unavailable over this transport.

### Default-On stdio tools

Default-on tools are exposed when a user intentionally starts Penguin's MCP server.

Safe workspace/read tools:

- `read_file`
- `list_files`
- `find_file`
- `grep_search`
- `analyze_project`

Project Management tools:

- `penguin_pm_list_projects`
- `penguin_pm_create_project`
- `penguin_pm_get_project`
- `penguin_pm_list_tasks`
- `penguin_pm_create_task`
- `penguin_pm_get_task`
- `penguin_pm_update_task`

Use `phase` and `readiness` to filter tasks before assigning work.
[`penguin_pm_update_task`](../api_reference/mcp-tools.md#project-management-tools)
previews edits by default. Applying an edit requires the reviewed
`expected_updated_at` value. A task claimed in the meantime stays with
its worker. Execution, review submission and approval have separate commands.

Blueprint tools:

- `penguin_blueprint_lint`
- `penguin_blueprint_graph`
- `penguin_blueprint_status`
- `penguin_blueprint_sync`

`penguin_blueprint_sync` defaults to dry-run.

### Runtime-Gated Tools

[Read-only audit workflows](dynamic-workflows.md) also need an explicit
user configuration setting and a trusted stdio host that presents approval
requests. Select the source with `--workflow-session SESSION_ID`. Scope the
server to these tools with `--allow-tool 'penguin_workflow_*'`.

Runtime tools are exposed only with:

```bash
uv run --python 3.11 --extra mcp python scripts/penguin_mcp_server.py --allow-runtime-tools
```

RunMode tools:

- `penguin_runmode_capabilities`
- `penguin_runmode_list_jobs`
- `penguin_runmode_get_job`
- `penguin_runmode_start_task`
- `penguin_runmode_start_project`
- `penguin_runmode_cancel_job`
- `penguin_runmode_resume_clarification`

ITUV tools:

- `penguin_ituv_capabilities`
- `penguin_ituv_status`
- `penguin_ituv_frontier`
- `penguin_ituv_signal`
- `penguin_ituv_mark_ready_for_review`
- `penguin_ituv_record_artifact`

Runtime mutation tools default to dry-run where applicable. Callers must explicitly pass `dry_run=false` to apply lifecycle or artifact changes.

## Example: Blueprint Control Plane

Create a project, dry-run sync a Blueprint, apply the sync, then inspect tasks:

```text
penguin_pm_create_project
penguin_blueprint_sync { dry_run: true }
penguin_blueprint_sync { dry_run: false }
penguin_pm_list_tasks
penguin_blueprint_status
```

This is the recommended first product-path test before starting autonomous RunMode execution.

## Example: Chrome DevTools MCP

Chrome DevTools MCP is a strong real-world test target for Penguin as host/client.

Recommended first config uses slim mode:

```yaml
mcp:
  enabled: true
  servers:
    chrome-devtools:
      command: npx
      args:
        - -y
        - chrome-devtools-mcp@latest
        - --no-usage-statistics
        - --no-update-checks
        - --slim
```

Privacy/safety note: Chrome DevTools MCP can inspect browser state. Use an isolated test profile for serious testing.

## Security Model

- External MCP host tools route through Penguin's tool permission path.
- Penguin-as-server denies dangerous low-level tools by default.
- Shell execution, file writes, browser automation, sub-agent spawning, and delegation are not exposed unless explicitly allowlisted.
- RunMode/ITUV tools require `--allow-runtime-tools`.
- Local STDIO MCP servers are trusted enough to run as local subprocesses; configure them deliberately.

## Current Limitations

- Desktop OAuth requires an HTTPS Streamable HTTP server with dynamic public
  client registration, PKCE S256 and an explicitly configured issuer.
- Runtime job records persist locally in ProjectStorage when a ProjectManager is available; orphaned non-terminal records survive restarts but are not controllable.

## Related Internal Docs

- `context/tasks/mcp.md`
- `context/architecture/mcp-runtime-surface.md`
- `context/architecture/mcp-runtime-job-records.md`
- `context/architecture/runmode-project-ituv-system-map.md`


## Runtime Job Durability

RunMode MCP jobs are persisted locally in Penguin's project database (`projects.db`) when a `ProjectManager` is available. The live MCP server still owns cancellation handles, so a restarted server can recover job history but cannot force-control an orphaned non-terminal Python thread from a dead process. Orphaned records are returned as `live=false`, `controllable=false`, with metadata explaining the missing live handle.


### Session, Artifact, And Checkpoint Reads

Penguin MCP also exposes default-on read-only handoff tools:

- `penguin_session_list`
- `penguin_session_summary`
- `penguin_artifacts_list`
- `penguin_checkpoints_list`

### Restoring a checkpoint

Choose an existing local session and a trusted stdio host that displays MCP
elicitation requests to a human. A host that automatically accepts requests
can authorize a restore on the user's behalf. Start the server with

```bash
uv run --extra mcp python scripts/penguin_mcp_server.py --allow-checkpoint-restore SESSION_ID
```

This enables `penguin_checkpoint_restore` only for that session. The flag is
independent of `--allow-runtime-tools` and requires full Core with session
tools. If a workflow source is supplied, it must name the same session.

1. Get a checkpoint ID from `penguin_checkpoints_list`. Pass it and the
   selected `session_id` to `penguin_checkpoint_restore` for a preview.
2. Set `dry_run` to `false` to request approval. The host displays the two
   IDs and message counts. Declining, cancelling or failing to respond
   within two minutes leaves the conversation unchanged.
3. Penguin checks for concurrent edits, saves the current nonempty transcript,
   and verifies that it can read that backup before replacing the messages.
   The result includes `backup_checkpoint_id`. Restore it with the same tool
   and another confirmation to undo the change.

The session retains its ID, settings, goal, tool receipts and provider records.
Restoring messages cannot undo changes to files, tasks or external services.
Only an idle, saved default-agent conversation is eligible. If another writer
changes it, reload the session and review a fresh preview. If a write fails,
`restore_failed` means the original file was preserved or put back.
`recovery_required` means that compensation also failed. Stop writes to the
session, repair storage, restart with the selected session, and review the
reported backup before restoring it. Do not retry blindly.


### MCP Resources And Prompts

Penguin's MCP server exposes conservative resources and prompts by default:

Resources:

- `penguin://projects`
- `penguin://project/{project_id}`
- `penguin://task/{task_id}`
- `penguin://session/{session_id}/summary`
- `penguin://docs-cache/{source}/{page}`

Prompts:

- `penguin_task_brief`
- `penguin_blueprint_outline`
- `penguin_runmode_handoff`

Disable them with `--no-resources` or `--no-prompts` when running `scripts/penguin_mcp_server.py`.


### Remote MCP Client Config

Penguin can connect to remote MCP servers over Streamable HTTP or legacy SSE when the MCP SDK extra is installed. Secrets should be referenced through environment variables, not inline plaintext tokens.

```yaml
mcp:
  enabled: true
  servers:
    sentry:
      transport: streamable_http
      url: https://mcp.sentry.dev/mcp
      bearer_token_env_var: SENTRY_MCP_TOKEN
      http_headers:
        X-Client: Penguin
      env_http_headers:
        X-Team-Token: TEAM_MCP_TOKEN
      startup_timeout_sec: 30
      tool_timeout_sec: 120
```

Legacy SSE servers can use `transport: sse` with the same `url` and header fields.

### Desktop OAuth

Use the `mcp` and `keyring` extras with MCP Python SDK 1.30 or later in the
1.x series. Unlock your system keyring. Define the entire server in your user
configuration file (`~/.config/penguin/config.yml` on Linux or
`%APPDATA%\penguin\config.yml` on Windows). If you set
`PENGUIN_CONFIG_PATH`, sign-in reads that absolute file alone.
Project definitions cannot opt into OAuth, even with remote server trust.

```yaml
mcp:
  servers:
    files:
      transport: streamable_http
      url: https://mcp.example.org/mcp
      oauth:
        issuer: https://login.example.org
        scopes: [files.read]
      default_tools_approval_mode: prompt
```

Replace the example addresses and scope with values supplied by your operator.
The resource and issuer must be HTTPS URLs with no credentials, query or
fragment. The resource metadata must identify this exact resource and name the
configured issuer first. Registration, authorization and token endpoints must
use the issuer's origin. Penguin refuses redirects and additional scopes.
OAuth cannot be combined with custom headers, bearer-token variables or a
local command. Servers must support public client registration with a
loopback redirect and PKCE S256.

```bash
penguin mcp login files
penguin mcp status --refresh --json
penguin --prompt "Use the files server to list the team handbook."
penguin mcp logout files
```

Only `login` opens the system browser. Its one-time callback listens on a
random port at `127.0.0.1` for up to three minutes. No prompt, status request,
tool invocation or refresh can start a new login. Missing or rejected grants
put discovery in `needs_auth` until a new sign-in and explicit reconnect or
a new CLI process. Run `penguin mcp login files` again after changing the
server name, resource, issuer or scopes.

Penguin encrypts each grant in a separate vault under the user configuration
directory. The native keyring holds its key. OAuth has no plaintext fallback.
A running client checks the current grant before each new HTTP request and can
refresh an expired access token. Logout deletes local credentials. It cannot
recall requests already sent or revoke an issuer's registration. Sign out
before renaming or removing the entry and revoke access at the issuer if
needed.

The local default agent can use these grants during headless `--prompt`,
`--run` and `mcp` commands. Desktop credentials are excluded from delegated
agents, ACP and web providers. A trusted local Python caller can wrap a
ToolManager operation with `mcp_operator_scope()` from
`penguin.integrations.mcp.operator`. Leaving the scope closes those
connections and invalidates inherited references.
