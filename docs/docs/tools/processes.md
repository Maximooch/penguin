# Managed shell processes

For a redelivered tool call or an interrupted mutation, see
[Retrying native tool calls](tool-delivery.md).

`process_start` launches a command and returns a `process_id`. Penguin captures
stdout and stderr continuously, even when no client polls the process.

## Protecting conversation archives

Ordinary local shell and Python permissions allow code to use the host's
filesystem. Restricting a file tool or authenticating a web session does
not isolate those commands. Detached child agents cannot start a host shell
or a local Python notebook. A standalone executor without a registry cannot
verify a named agent's relationship to its parent, so use the default local
actor there. An agent explicitly sharing the parent's session is still
subject to the parent's command permissions.

To protect local transcripts, start Penguin with the process environment
variable `PENGUIN_ARCHIVE_PROTECT_COMMANDS=true`. A project `.env` file and
tool arguments cannot select or disable this policy. Restart after changing
it. The check applies to new managed processes, including named processes
and `execute_command`. It cannot revoke an existing process or contain a
different program launched outside Penguin.

On Linux the protected shell needs a current, system-installed
[bubblewrap with descriptor mounts](https://github.com/containers/bubblewrap/releases/tag/v0.10.0)
and enabled user namespaces. The requested directory must be inside an
authorized project checkout separate from the data workspace. The child
sees the directory read-only at `/project`, system programs and libraries,
and temporary storage. It receives a minimal environment, no host network,
no data workspace, and no transcript mount. Every file already present in
the checkout can be read, so keep credentials and private data outside it.
Use [the scoped archive tools](../system/memory-system.md) for transcript
lookups. Local notebooks and protected shell launches on unsupported hosts,
including Windows and macOS, are refused.

The separate `PENGUIN_KERNEL_SANDBOX=workspace` and `strict` modes limit
host writes to the permitted working directory and require Linux bubblewrap
or macOS Seatbelt. These modes still allow host reads. The strict mode
additionally restricts outbound network traffic. Archive protection takes
precedence if both settings are present. A missing wrapper, an unverified
nested sandbox or a rejected mount never retries the command outside the
sandbox. Remove tool environment overrides before launching a protected
command. On a shared server, provide tenant isolation around the entire
runtime, including any independently configured tools or services.

## Process lifecycle

`process_status` accepts a `process_id` and returns lifecycle, exit code,
completion reason, and capture errors immediately. It does not consume output,
advance a cursor, or stop the process. Like polling, it is restricted to the
launching session and agent. Processes survive assistant turns within the same
backend lifetime; restarting the backend is not a process recovery mechanism.

`process_poll` waits up to `wait_ms` (default 5000, maximum 60000) for new output
or completion. Omit `since_sequence` for incremental reads by the current agent.
Pass `since_sequence: 0` to replay retained output. Pass a prior `next_sequence`
to resume an explicit read: the cursor is exclusive and starts at zero. This
corrects the previous off-by-one meaning of `next_sequence`.

Tool-call completion (`status`) is separate from child lifecycle
(`process_status`: `running`, `draining`, or `exited`). A quiet wait returns
`no_new_output: true`; it does not terminate the child. The reasoning loop allows
quiet process waits without an implicit no-output deadline. Explicit iteration,
token, and process timeout limits remain in force. Loop diagnostics distinguish
tool-call completion from process lifecycle and retain the process ID and cursor.

Repeated identical non-wait tool results get one corrective model turn before a
stale-loop stop. Recovery uses retained results rather than automatically
replaying commands or mutations. Output-length continuation comes from PR #106.
Silent commands are compared using their arguments and exit/output metadata,
so different successful commands do not collide just because both print nothing.

By default, `execute_command` and `process_start` connect stdin to the null
device. Set `"stdin": true` on either launch tool to keep a writable pipe for
`process_write_stdin`. Legacy ActionXML `process_start` keeps stdin open for
`process_send`.

`process_write_stdin` sends UTF-8 input with a `timeout_ms` deadline (default 1000,
range 1–60000), including time queued behind another writer. Writes return
`bytes_written`, `bytes_total`, and `bytes_remaining`. These count bytes accepted
by the pipe, not bytes read by the child. Backpressure returns
`stdin_write_timeout`; cancellation ends the write and leaves the child running.
A partial write can end within a multibyte character. Do not resend the whole
input after a partial write: accepted bytes cannot be undone. The text-only API
does not support resuming at an arbitrary byte boundary.

Waiting polls release the process condition; explicit replay and other consumers
can inspect output immediately. Automatic cursor and retry-cache updates remain
atomic, including concurrent reads from the same consumer.

`process_stop` interrupts, terminates, or kills
the owned process group, escalating when necessary. Processes use pipes, not a
PTY. POSIX hosts use Bash; Windows hosts use native `cmd.exe /d /s /c`.
Use cmd syntax on Windows or invoke PowerShell explicitly. Windows capture
checks pipe readiness with `PeekNamedPipe` and waits between scans (20 ms),
including when both streams close before the process exits. It supports Python
3.11 without `os.set_blocking` or socket-only selectors on subprocess pipes.

On Windows, Penguin starts the shell suspended and assigns it to a
[Job Object](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)
before it runs. Stop and timeout terminate the job, which includes local child
processes even after the shell exits. Interrupt first attempts Ctrl+Break.
Cleanup and retirement close the job handle and end any remaining job members.

Some packaged applications, including Microsoft Store Python, can start via
an OS broker outside the job. While the shell is alive, Penguin also records
and stops descendants it can observe. Once their parents exit, processes
outside the job may be unreachable. Remote work started over SSH can also
continue after the local client stops.

Penguin keeps the host's existing job restrictions. If the host blocks
[nested jobs](https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-assignprocesstojobobject)
or Penguin cannot resume the suspended shell safely, the command returns
`start_failed` and the shell is reaped.
Memory is bounded to 256,000 output characters and 10,000 chunks per process.
Large reads report `truncated` and `history_lost`. The `log_path` points to captured
output under `${PENGUIN_WORKSPACE:-~/penguin_workspace}/process-logs`; logs remain
after cleanup. Each log retains up to 32 million characters, after which
`log_truncated` is true. Logs may contain command output that is sensitive;
files are created with private permissions. Explicit replay reads are independent
of automatic consumer cursors. A zero-size read does not advance a cursor.

When output is truncated, pass the returned `ref_id` to `read_ref` to retrieve
more text without rerunning the command. For example,
`read_ref(handle="process_…", offset=0, limit=4000, grep="ERROR")` returns
matching lines. The handle belongs to the launching session and agent and can
expire when the registry fills or the backend restarts. Poll the process
again to obtain a fresh registration while its output is retained.

**Migration** — `read_ref` accepts registered handles only. For an actual
file or log path, use `read_file`, which checks the active file permissions.

An exited shell can leave descendants holding its pipes. Penguin drains final
output for a bounded grace period and reports `streams_closed: false` if those
pipes did not reach EOF. Stop/cleanup still target the owned process group.

## Short and long commands share one runtime

`execute_command` now uses the same managed processes as `process_start`:

```json
{"command": "du -x -d1 ~", "yield_time_ms": 1000, "timeout_seconds": 600}
```

The tool waits up to `yield_time_ms` (default 1000, maximum 60000) and returns
bounded output. If the command is still running, use the returned `process_id`
with `process_poll`. The yield deadline does not terminate the command.
`timeout_seconds` is an independent termination deadline which remains active
in the background. If omitted, `PENGUIN_TOOL_TIMEOUT` supplies the deadline when
set; otherwise there is no execution deadline. Timeout and cancellation preserve
partial output and the log path. A nonzero exit is an error result.

The command schema also accepts `cwd`, `env`, and `max_chars`. The direct Python
`ToolManager.execute_command(command, cwd)` compatibility method returns text
for a short successful command and JSON metadata for a yielded or failed command.
The tool API always returns structured metadata. Automatic process polls enforce
a minimum five-second wait when quiet, even if `wait_ms: 0` is requested. Explicit
cursor reads may use zero wait for UI/log inspection.

Process access is scoped to the launching session and agent. Model-supplied
arguments cannot override that ownership. Provider call IDs identify retried
launches and reads; cached read responses are replayed without advancing the
cursor twice. Retry responses are retained for the most recent 128 calls per
process. The shared registry holds at most 128 handles. When it fills, a new
command retires an exited handle, preferring the oldest consumed result and then
the oldest unread completion. Running and draining commands are never retired.
Explicit and automatic final polls both count as observing completion; delivery
of a completion notification alone does not mean its output was read.

Retirement closes stdin and saves ownership, exit metadata, and cached read
responses under a private `process-logs/retired-*` directory before releasing
the handle. Existing cached calls still replay, including retried command
launches. Other calls to a retired handle return `process_result_expired` with
the exit code and retained `log_path`; read that file to recover output. Reusing
the original launch call ID never restarts a retired command. These receipts
share the logs' disk retention policy; handles and retry state do not survive
server restart. Pending completion notices expire with their handles.

If every slot is running or draining, `process_limit_reached` reports state
counts, the limit, and the caller's active process IDs, states, and ages in
`owned_processes`. Wait for completion or stop an owned command that is no
longer needed before retrying the launch.

## Completion notices

A command that yields, or one launched with `process_start`, queues one completion
notice for its owner. The UI event stream receives scoped `tool.process.output`
snapshots and `notification.process.completed` events, plus a completion toast.
Output snapshots contain a bounded tail; the log is the retained output source.
At the owner's next reasoning step, Penguin adds a lifecycle notice to its
conversation. A final poll acknowledges the notice without consuming another
reader's output. Output text is never inserted as a system instruction.

Completion does not start an overlapping model turn or automatically restart an
idle conversation. The UI can notify while idle; the model sees its notice on
its next step. This keeps completion delivery inside the existing session turn
ownership rules. A server restart does not restore in-memory notices.

Cancelling an active `execute_command` wait terminates its process group.
Cancelling a `process_poll` ends the wait and leaves the background process
available. Use `process_stop` to terminate that process. Web shutdown and normal
interpreter exit clean up owned processes. Force-killing the interpreter cannot
run cleanup hooks.

## Execution root and terminal outcomes

Both launch tools default to ToolManager's resolved execution root. Missing,
null, or invalid request-context directories use that root; an explicit tool
`cwd` overrides the default. This propagation uses the existing root resolver
and does not change permission policy.

A natural nonzero exit returns `status: error` and `error: command_failed` across
immediate command results, final polls, and completion events. Timeout and output
capture failures retain their specific errors. A successful `process_stop`
operation remains completed and reports the child's `completion_reason` as
`cancelled`; cancelling an active command wait reports `status: cancelled`.

Broader permission contracts and inherited CI failures are tracked in
`context/tasks/process-runtime-follow-ups.md` in the repository.

## Ordered batch inputs

Ordered batches accept either a JSON object or its serialized JSON string at
synchronous and asynchronous dispatch boundaries. Malformed/non-object payloads
are rejected before authorization or execution; decoding does not bypass child
preflight, serial execution, or per-child permission checks.

## Large tool results

Model-visible tool results default to a 24,000-character preview, now retaining
both the beginning and end with an explicit omitted-character marker in between.
This avoids losing headers while keeping final errors and summaries visible.
When a tool-output artifact directory is available, the full returned text is
saved there and its path appears in the preview (unless the configured budget is
too small to fit the notice). Read or search that artifact for omitted content;
do not rerun a command or mutation merely to retrieve its output.

`PENGUIN_TOOL_OUTPUT_MAX_CHARS` overrides the engine's preview budget; a value of
`0` or less disables this layer of truncation. Tool-specific limits such as
`process_poll.max_chars` still apply independently; process output is retained
in the process log indicated by `log_path`. A tool-result artifact preserves
what the tool returned, not output already omitted by an upstream tool limit.
