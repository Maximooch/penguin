# ACP editor integration

Install `penguin-ai[acp]`, then configure your ACP client to execute `penguin acp`
in the authorized workspace. This starts a stdio agent directly, without a web
server. Configure the Penguin provider as usual before starting the agent.

Current baseline: new sessions, text and resource-reference prompts, streamed
assistant text, scoped tool approvals, and cancellation. Tool starts/results
and todo plans are delivered as native ACP updates with stable call IDs. Display
output is bounded; file locations are resolved inside the session workspace.
Canonical asynchronous file edits expose native before/after snapshots from
the authorized transaction, without additional file reads. Snapshots are complete
or explicitly omitted above 128 KiB (16 files per tool call); deletion remains
a textual result. Other returned unified diffs remain diff text. Interrupted tools receive failed terminal updates;
duplicate and unrelated-session events are suppressed. ACP-created sessions
store workspace ownership in Penguin's native session store and visible updates
in an append-only journal beneath that store. Load replays the journal before
returning; resume restores without replay; close detaches without deleting history. List supports
workspace filtering and pagination. Legacy sessions without ACP ownership are
not exposed. Interrupted tool entries replay as failed, without re-execution.
Turns and lifecycle operations are serialized because the core conversation
manager is shared. Embedded context is supported with persistent attachment
storage. PNG/JPEG/WebP image input is advertised only for a vision-enabled model.
Client MCP servers are scoped to the session and combined with configured
Penguin servers. Stdio, HTTP and SSE transports use the existing MCP client;
tool execution still passes through normal tool permissions. Client environment
values are literal and client credentials are not persisted in the transcript.
Servers must be resent on load/resume and are closed with the session.
Configured model selection is exposed as an ACP session option. It uses
request-scoped model/runtime overrides and does not change other sessions or the
global default. Build mode uses normal permission policy; Plan mode is offered
only while the tool permission enforcer is enabled and blocks mutating tools.
Mode/model settings persist across resume. `/status` and `/mcp` provide read-only
session information without making a model request. Owned session deletion and
experimental negotiated child sessions are described below. Do not
interpret this as full ACP parity.

Provider authentication uses the existing local Penguin configuration. This
adapter does not advertise an interactive ACP authentication flow. Model choices
that lack configured credentials are rejected without changing the session.

Resource links are passed to the agent as clearly labeled context references.
The adapter does not fetch their contents or grant file/network permission. Local
file URIs must resolve inside the session workspace, including after decoding
and symlink resolution. Ordinary tools and permission policy govern later reads.
Remote URIs remain references, without an automatic network request.

Images and embedded binary resources are stored by content hash under the native
session store's `acp-assets` directory. Images use Penguin's native image input;
binary resources become inert attachment references. Embedded text remains
labeled untrusted context. Per-binary limits are 10 MiB, total attachments 20 MiB,
and images 40 million pixels. The bytes remain available after close so future
turns can reuse their attachments. No attachment is executed automatically.

Diagnostic prints go to stderr; protocol frames always go to the original
stdout stream, including on Windows. Clients must keep stdin open for the session
and send newline-delimited JSON-RPC. Provider errors become protocol errors;
explicit provider stop reasons are preserved.

## Validation

Streaming appends one record per update rather than rewriting growing history.
Native model state is checkpointed at turn boundaries. An incomplete final
journal write is discarded on recovery; malformed complete records fail closed.
Loading replays history only to the client; it does not inject the full transcript
into model context or bypass Penguin's context-window policy.

`python -m pytest tests/integrations/test_acp_server.py tests/integrations/test_acp_wire.py -q`

The suite uses the official SDK client over subprocess stdio and the real CLI
entrypoint with a deterministic fake provider core. This proves routing/framing,
not a live provider or editor interaction. An actual editor smoke test remains
required before claiming the complete user workflow.

October 28 code-head validation (#151): 111 combined ACP, native Windows process
and environment-policy checks passed on Windows Python 3.11.14, without skips.
Scoped Ruff and pinned uv 0.11.2 lock validation passed. #149's full CI matrix
passed; final code-head CI is tracked separately from local results.

The current implementation/unsupported-feature matrix and draft dependency
graph live in [the conformance audit](../context/tasks/acp.md). Optional editor
filesystem/terminal RPCs, parallel root turns, persisted
permission grants and interactive ACP authentication remain deliberately absent.

Additional session roots are accepted only as absolute existing directories inside
the adapter's launch-authorized roots. They are fixed during a turn; loading or
resuming activates the complete supplied list (omitting it narrows to cwd alone).
Roots are reported by session/list. They preserve cwd as the relative
path base, propagate to child file-tool scopes and permit resource references and
native diff locations in those directories. File-tool attempts outside the scoped
set are rejected even if an ordinary tool context tries to override the root list.
The session's private attachment-copy directory is also available to file tools,
so attached resources remain usable; other sessions' storage is not included.
This is a file-tool boundary, not an OS sandbox for shell commands or MCP servers.

Clients advertising both text-file RPCs may opt into `file_access=client` through
session config. Local tools remain the default. In client mode, reads observe
the client's text buffer and writes replace it through `fs/write_text_file`;
path and Plan-mode checks happen first. Unsupported file tools are hidden and
explicit direct calls fail, with no silent local fallback. Backup requests fail
because ACP's text-write RPC has no backup/atomic-commit guarantee. Requests are
bounded to 2 MiB and reads default to at most 2,000 lines. Local shell/code tools
are hidden and rejected in this mode to avoid mixing client buffers with local
execution unless client terminal routing is explicitly selected.
The selection persists, but reload fails if the new client lacks the required
RPCs. The current adapter still requires a locally visible session directory;
fully remote virtual directories need a separate path/authority model. This
opt-in mode requires a client using the same canonical workspace paths; the
client must enforce its own filesystem/permission contract. The agent resolves
local symlinks and checks active roots before RPC, and acknowledges a write only
after the client reports completion.

Clients also advertising terminal support can select `client_terminal=client`
while client file mode is active. `client_shell` explicitly selects cmd,
PowerShell, or POSIX sh (default matches the agent host). `execute_command` then
uses the client's create/wait/output/release lifecycle with a terminal content
card; the command never launches on the agent host. These foreground commands
default to 60 seconds and accept deadlines up to 600 seconds. Output is bounded
to 64 KiB and `max_chars`. Only explicit validated environment overrides are
sent, never the host environment. Cancellation attempts kill/release, including
a bounded wait for a late create response; incomplete cleanup is reported.
For work across prompts, select `client_terminal=managed`. The editor must
support terminal RPCs and client file mode. This adds `process_start`,
`process_poll`, `process_status` and kill-only `process_stop`.
`execute_command` yields after three seconds by default. Set `yield_time_ms`
to zero to receive a handle as soon as the editor confirms creation. Both launch
tools retain the same 60-second default and 600-second maximum lifetime.
A poll reads a bounded tail snapshot. Repeating it may show the same text.
There is no cursor or terminal stdin RPC.

A handle belongs to the initiating agent in the current root session on that
connection. Child sessions cannot use these handles. Up to four commands per root
and 32 per adapter may run. The most recent 64 completed handles are retained.
Stop live commands before changing the file or terminal backend, reloading or
deleting. Closing requests termination and release. Reopening restores the mode
and shell only. A failed connection, timeout or kill request without an observed
exit leaves the outcome unknown. Verify it in the editor before retrying.
A client must enforce its own execution and filesystem policy. Local mode keeps
Penguin's managed-process interface.

Read/write permission prompts for one canonical file may offer an exact-resource
grant until close or a remembered grant for that saved session. Grants bind the
tool, operation, agent, mode, policy fingerprint, workspace roots and file backend;
they cannot override a denied operation. No process, network, delete, wildcard or
global grants are added. `/permissions` shows counts and `/permissions reset`
revokes this session's retained grants. Closing clears ephemeral grants; remembered
grants are restored from native session storage. A cancelled/denied prompt never
creates a grant.

## Planned PR series

1. Baseline resource inputs, protocol output, failures and wire validation (implemented).
2. Tool results, plans, bounded output and native canonical-edit snapshots
   (implemented); process output also updates outside the initiating turn.
3. Session persistence, history replay, list/resume/close/delete (implemented).
4. Image and embedded-resource input (implemented).
5. Per-session client MCP servers (implemented; SDK 1.x compatibility pin).
6. Model/mode selection and command discovery (implemented); interactive ACP
   authentication remains unsupported, using existing local provider setup.
7. Child-agent and background-task visibility using negotiated capabilities.
8. Remaining client filesystem/terminal integration, concurrency and interop audit.

Stable v1 requirements and negotiated optional capabilities are separate from
draft v2, draft subagent protocols and client-specific AIR extensions. Each PR
must document precisely what it advertises and proves. The process/subagent
runtime reliability PR is a dependency of later runtime-backed integrations,
not part of the baseline.

## Experimental child sessions

Clients that explicitly advertise the current draft `clientCapabilities.subagents`
receive separate child-session associations, observed directed messages, tool
updates, public assistant output and work-state changes. Announcement precedes
all child traffic. The SDK currently drops that draft capability, so the stdio
transport observes it before SDK validation; ordinary RPC dispatch remains in
the SDK except published `session/delete` and `session/prompt`, dispatched through
explicit schema-validated handlers for deletion and exact-request cancellation. No
draft updates are sent without negotiation. This is the current
subagent RFD, not ACP v2 or the older AIR-specific shape.

Background children with independent runtime tasks may advertise targeted cancel.
Foreground children sharing their parent's task do not advertise independent
cancel, since cancelling that task would also cancel the parent. On reload,
historical associations carry no effective cancel authorization, and current
activity is unknown unless this process still observes a live child. Nested
parentage is retained. Clients without the draft capability get ordinary parent
tool cards instead. Shared-session children do not become fake separate sessions.

The current tests use the real runtime lifecycle producer with deterministic
core/scope fixtures over raw stdio, plus cancellation and replay contracts. They
do not claim verification in a particular GUI editor. Background shell-task
client-specific goal extensions remain separate work.

## File changes in the editor

Canonical local writes, exact edits and patches report complete snapshots
after successful publication, including the actual line endings. Both native
tool dispatch and legacy action handlers use the same transaction evidence.
The create-only tool refuses an existing path. Use `write_file` to replace
an existing text file. The editor receives no file image for a failed create,
a denied action or a rolled-back transaction.

Each image pair is limited to 128 KiB. A dispatch can include at most 16 paths
and 256 KiB of snapshot content. Deletion, binary data and oversized images
produce omission notices. Snapshots never contain a truncated file.
Client buffer RPCs and externally applied Git patches lack a verified pair of
transaction images. These operations keep their textual results.

## Background processes

Real scoped process events create separate execution cards that remain live after
the initiating model turn. They show a bounded output tail, exit status and
capture failures. Replaying a saved root or child card reads a non-consuming
snapshot only if the supervisor and process instance IDs still match, the
session and agent own it, and its working directory remains authorized.
A legacy card without that evidence, a recycled process ID or a restarted
supervisor yields an unknown outcome. A saved card grants no authority to
issue a signal or resume work. Verify the command's effects before rerunning.
A closed root stays reserved while an owned child process remains unresolved.

The producer regression runs a real subprocess on Windows and Linux. It includes
the separate Windows ProcessRuntime capture fix (#146) as an explicit dependency.
On Windows, managed processes start suspended and enter a Job Object before
running. See [process ownership and limits](docs/tools/processes.md) for the
scope of cleanup. The editor's own terminal processes have a separate lifecycle.

`session/delete` is advertised only by the transport with its installed handler.
It rejects busy sessions and unresolved background processes, checks indexed ACP
workspace ownership, and deletes the native conversation plus its replay journal
and attachment directory. Close merely detaches; delete is permanent.

## Questions

The actual Penguin question tool uses form elicitation when the client explicitly
advertises it. This optional SDK feature remains experimental. Single-choice,
free-text and fixed multi-choice answers are validated before resolving the
question. Unsupported clients and custom multi-select questions receive the
question and choices as text for the user's next message, and the pending tool
request is rejected immediately rather than waiting for a missing web UI.
Cancellation and disconnect reject pending forms; late replies cannot revive
them. No answers or approval authority are inferred from a declined form.

Context usage comes from Penguin's session-scoped telemetry after each turn or
from an explicitly scoped token event. The adapter sends current context tokens
and window size, not an invented spend figure. Global, missing, malformed and
unknown-window data are omitted; no runtime-wide usage is attributed to a session.

## Cancellation during setup

Use [ACP request cancellation](https://agentclientprotocol.com/protocol/v1/cancellation)
with the original JSON-RPC request ID for `session/new`, `session/load`,
`session/resume` or an active or queued prompt. String and numeric IDs are
distinct. Stale requests cannot stop a different turn. `session/cancel`
continues to target a whole prompt turn.

While setup is pending, cancellation returns error `-32800` after cleaning
up the candidate provider and isolated runtime. Initialization may need to
finish before the new runtime can close. A cancelled reload preserves the
previous roots, permissions and provider. The client may have observed some
historical notifications already. Discard that partial replay and load again.
After commit the adapter sends the successful response even if a cancellation
arrives while it is being written. Deletion and short control operations do
not support request cancellation.


## Integrated live baseline verification

The integration was exercised with Penguin's own stored ChatGPT OAuth login and a live `gpt-6.1-sol` model, using a temporary workspace. No credentials from other applications were imported. ACP startup now activates only its configured provider's existing credential through Penguin's credential service; it does not require a separate environment-token bootstrap.

The live checks covered MCP echo discovery/invocation, file read/write with an approval request, a denied write with the preexisting canary unchanged after the complete turn, PNG vision plus embedded text, close/load and fresh-process history recall, active cancellation, and simultaneous isolated sessions writing separate files. The denial run attempted one `write_file` and no alternative mutating tool.

Live testing found and corrected three additional integration defects: configured approval/path rules were not passed to the workspace policy; the default model tool allowlist omitted negotiated MCP tools; and startup discarded explicit vision support. These paths now have deterministic regression coverage, including configuration loaded through `PENGUIN_CONFIG_PATH` and an explicit tool allowlist that still excludes unselected MCP tools.

For a ChatGPT-backed provider already connected in Penguin, select `provider: openai` and `client_preference: native` in the normal configuration. `client_preference: openai` is not the native-adapter selector. Keep the workspace and model choice explicit for acceptance runs. The documented optional-feature and recovery limits above still apply; passing these checks is a baseline acceptance result, not a claim of complete protocol parity.
