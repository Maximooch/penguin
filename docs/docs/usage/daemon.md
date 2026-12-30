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
