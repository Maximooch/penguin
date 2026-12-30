# Local workspace daemon

The daemon runs the [Penguin web API](web_interface.md) for one workspace.
The default address is `127.0.0.1:18789`. It runs as your current user, keeps
the existing web authentication settings and disables development reload.
Starting the daemon does not install a service or schedule work.

## Run a workspace

Use the same workspace for each command. Omit `--workspace` to use
`PENGUIN_WORKSPACE` or the configured workspace. The daemon uses the selected
directory as its starting directory and initial project root.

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

The `status` command reports the PID, uptime, workspace, log path and readiness.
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


## Scheduled reports

The local daemon can run a finite number of tool-free reports. Each report
uses a fresh conversation with the primary agent and an explicitly selected
model. It cannot claim a task, call tools, spawn agents or inherit interactive
[workspace notes](workspace_notes.md). A normal web server does not run the
scheduler. No OS scheduler or separate service is necessary.

### Approve a schedule

Prepare a JSON job file. This example requests up to five weekday reports
when the set of ready tasks in a project changes.

```json
{
  "id": "weekday-review",
  "cron_expression": "0 9 * * 1-5",
  "project_id": "proj_example",
  "provider": "ollama",
  "model": "my-local-model",
  "api_base": "http://127.0.0.1:11434/v1",
  "prompt": "Group ready tasks by area and identify the first item to review.",
  "max_runs": 5,
  "maximum_micros": 25000,
  "timeout_seconds": 120,
  "delivery": "human"
}
```

Review the prompt, workspace, model, provider, endpoint, caps and cadence
before running `add`. The command authorizes future model calls. Use the same
`--workspace` and `PENGUIN_DAEMON_HOME` for all commands and the daemon.

```bash
penguin schedule add --spec report.json
penguin schedule list
penguin schedule history weekday-review --limit 10
penguin schedule pause weekday-review
penguin schedule resume weekday-review
penguin schedule remove weekday-review
```

The first occurrence is strictly in the future. Registration does not start
the daemon. A running daemon checks for work every five seconds. Change an
existing definition by removing it, waiting for any active attempt to drain,
and explicitly adding the new definition. The same controls are available in
`penguin.scheduler.SchedulerService` with a local `ProjectManager`.

### Cadence, admission and privacy

- Choose one cadence. A cron expression has five numeric UTC fields for
  minute, hour, day of month, month and weekday. It accepts lists, inclusive
  ranges, wildcards and steps such as `*/15`. Sunday is 0 or 7. If both day
  fields are restricted, either can match. To use a heartbeat, replace
  `cron_expression` with `"interval_seconds": 900` and specify a project.
- A heartbeat requires an active local project. Cron can omit `project_id`
  for an unconditional report. With a project, empty or unchanged ready work
  costs no model tokens. The prompt receives a count and up to 32 ready-task
  identifiers and short titles. Project text is untrusted input. The report
  does not advance the tasks.
- Specify the configured provider and model exactly. Omit `api_base` for
  the provider default. `agent_id` defaults to `default` and must name the
  current primary agent. A changed target skips the occurrence.
- `max_runs` is 1–10,000 dispatches. `maximum_micros` is a positive cost
  reservation in millionths of a currency unit per dispatch. The cumulative
  allowance is their product. An unknown cost consumes the full reservation.
  Reported cost can exceed the reservation. An overrun or three consecutive
  failures pauses the [automation ledger](task_management.md#local-automations).
  A manual schedule resume does not reset that ledger. The timeout defaults
  to 600 seconds and can be set between 1 and 3,600 seconds.
- The default `history` delivery records a local result. `human` also sends a
  reference to the local MessageBus. Use the session ID from history to open
  the answer. A failed notification never retries the model call. Protect the
  job file, transcript and daemon state as private data. The model receives
  the prompt and any selected task details.
- Schedule intent and due-slot receipts live in the private daemon directory.
  The workspace's project database records Run history and cost reservations.
  Concurrent owners cannot dispatch the same occurrence. Missed slots coalesce
  into one. Reversing the clock does not replay a slot. A confirmed dead
  owner leaves an interrupted record. An ambiguous owner keeps its slot
  reserved. History retains the most recent 1,000 skipped slots per job as
  well as dispatch records.
