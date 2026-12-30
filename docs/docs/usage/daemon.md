# Local workspace daemon

The daemon runs the [Penguin web API](web_interface.md) for one workspace.
The default address is `127.0.0.1:18789`. It runs as your current user, keeps
authentication enabled and disables development code reload. The supervisor
replaces its worker after a valid configuration change. Starting it activates
existing schedules and explicitly authorized timed goals once the core is ready.
It never creates schedules or installs a service on its own. See the
[gateway guide](./gateway.md) for the dashboard, schedules and channel clients.

## Run a workspace

Use the same workspace for each command. Omit `--workspace` to use
`PENGUIN_WORKSPACE` or the configured workspace. An explicit `--workspace` also
selects that directory for tools unless you give `--project`. Without either
flag, the project comes from `PENGUIN_PROJECT_ROOT`, `PENGUIN_CWD` or the
launch directory, in that order. Run from a trusted directory. Selecting a
different project never grants a second daemon ownership of the same workspace.

```bash
penguin daemon start --workspace ~/penguin_workspace
penguin daemon status --workspace ~/penguin_workspace --json
penguin daemon logs --workspace ~/penguin_workspace --lines 50 --follow
penguin daemon stop --workspace ~/penguin_workspace
```

Use `penguin daemon run` to stay in the foreground. Ctrl-C requests shutdown.
The `start` command detaches the process and waits for readiness. Both forms
accept `--port` or `PENGUIN_DAEMON_PORT` and restrict `--host` to `127.0.0.1`,
`localhost` or `::1`. Connect clients to the selected port explicitly, for
example with `penguin --url http://127.0.0.1:18789 --no-web-autostart`.

The `status` command reports the supervisor PID, uptime, workspace, project,
worker generation, log path and readiness.
It verifies both the boot identifier and the `ready` field from
`GET /api/v1/health`. An unrelated server on a reused port cannot satisfy
that check. The exit code is zero when ready and nonzero otherwise. The
`start` and `stop` commands accept a positive `--timeout` in seconds, default 45.
A timeout during startup requests shutdown of that launch. A timeout during
shutdown leaves the request pending so active cleanup can finish.

An OS lock in a private, workspace-specific directory under
`~/.penguin/runtime` prevents a second gateway from owning the same workspace.
Set `PENGUIN_DAEMON_HOME` consistently across commands if relocating this area.
Keep it private and outside tool-writable project directories. The directory
contains the rotating `gateway.log`, a lock and the current PID record.
The local credential cache remains separate. Supervised startup never prints
a bootstrap URL or startup token. Treat logs as private operational data.

A stop request must match the running instance's boot identifier. Penguin
never sends a signal using a PID read from disk. If a process crashes, the OS
releases its lock. A new launch can safely replace the stale record.

## Recover automatically after a crash

Automatic recovery requires a user service. Stop any standalone daemon first.
Preview the exact service files and then opt in if the interpreter and
workspace paths are stable.

```bash
penguin service install --dry-run
penguin service install
penguin daemon status --json
penguin service uninstall
```

On Linux, Penguin enables `penguin-gateway.service` with `systemctl --user`.
On macOS, Penguin loads `ai.penguin.gateway` as a LaunchAgent for the current
GUI session. Each starts at login and restarts on failure. The OS user
session determines availability after logout. Windows supports foreground and
detached execution. On any platform use `--dry-run --platform linux` or
`--dry-run --platform darwin` to inspect templates without registration.

Service files store absolute interpreter and workspace paths. They do not
copy shell API keys. Configure credentials in your user settings and verify
the service manager has the required tools on its PATH. Uninstall the old
service before changing workspace, port or Python installation. Penguin
refuses to overwrite units owned by another application or workspace.
Uninstalling leaves workspace data and logs intact.

## Timed session goals

The daemon checks for explicitly authorized, time-limited goals once its
runtime is ready. Existing goals without a time allowance stay under manual
control. The session must have a saved working directory. Use the
[goal API](api_usage.md#pause-and-resume) with a local credential, or send a
command as the text of an HTTP chat request for that session.

```text
/goal Improve startup performance and verify the benchmark /time 5h
/time 1h30m
/goal pause
/goal resume
```

`/247` and `/goal` accept the same arguments. The HTTP command parser accepts
whole hours, minutes and seconds in descending order, such as `5h`, `45m` or
`1h30m15s`. A standalone `/time` starts a fresh allowance for the current
goal. It can also set a deadline on a running attempt owned by this process.
Setting a budget on paused work leaves it paused until you resume it.
Dedicated TUI controls for time budgets are outside this release.

The UTC deadline includes pauses and time spent offline. A run can finish
early by reporting verified completion. Explicit partial progress allows
another attempt once the session is idle. A busy stream, request, tool or
goal mutation prevents an overlapping attempt. Explicit run limits, missing
input, provider failures, exhausted token budgets and ambiguous outcomes stop
automatic retries. Pausing fences late results from an existing attempt.

At expiry Penguin saves `goal.status = "paused"` and
`goal.last_result.status = "time_budget_reached"`. The result includes
reported progress, attempt and action counts, iterations, goal token usage and
an explicit indication that acceptance remains unconfirmed. An expired goal
requires a new allowance and an explicit resume. The deadline cancels the
running task. It cannot undo external effects already committed.

Automatic continuation also requires a private record in the daemon control
directory. The record binds the saved objective, scope, deadline and latest
checkpoint to the local session. Copying workspace JSON, restoring a session
on another machine or presenting a one-turn Link credential cannot grant
unattended execution. Use the same user, workspace and daemon home after
restart. A missing authorization, changed scope or unknown process owner
prevents continuation. Penguin recovers only confirmed dead owners on the same
host and PID namespace. Review unresolved tool calls before manually resuming.

## Maintenance

```bash
penguin maintenance run --dry-run --json
penguin maintenance run --json
```

A pass reconciles the workspace and agent session indexes, counts sessions
and active goals, and applies the existing retention policy to the local
runtime event ledger. A custom ledger outside the workspace is skipped.
Maintenance does not run a provider or rewrite the underlying transcripts.
The preview reports the stores and whether ledger cleanup would run.

To opt in to a daily pass at 03:15 local time, add `--maintenance` to
`penguin service install`. This adds a systemd user timer or a scheduled
LaunchAgent. Uninstalling removes those units along with the gateway.
