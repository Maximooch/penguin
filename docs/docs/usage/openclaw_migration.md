# From OpenClaw to Penguin

Start with one project and one recurring job. Keep the original workspace,
credentials, sessions and schedules intact until you have verified the replacement.
This guide migrates instructions and behavior manually. Penguin uses its own
session storage, tool permissions, and scheduling database.

## 1. Move workspace instructions

In the target project, create `.penguin/workspace/agents/`. Review each source
file for secrets, outdated tool names and instructions tied to a particular channel.

| Existing material | Penguin destination | Review before copying |
| --- | --- | --- |
| `SOUL.md` | `.penguin/workspace/SYSTEM.md` | Identity and operating principles. |
| `AGENTS.md` | Selected sections in `SYSTEM.md` or `TOOLS.md` | Preserve any existing repository instructions. Remove commands for other runtimes. |
| `USER.md` and profile notes | `CONTEXT.md` | Only shared context suitable for every connected agent and relay. |
| `TOOLS.md` | `TOOLS.md` | Replace executable paths, workspace paths and old tool names. |
| Private long-term notes | `MEMORY.md` | Keep out of Git. Automatic injection is limited to direct main CLI conversations. |
| Agent-specific rules | `agents/ID.md` | Use the exact ID of a registered Penguin agent. |
| Heartbeat checklist | A short scheduled prompt, optionally referring to a reviewed project file | Recreate frequency, time zone and delivery explicitly. |

Add `.penguin/workspace/MEMORY.md` to your project's `.gitignore` before
moving private notes. Penguin automatically includes only the workspace files
listed above. Save them as UTF-8 and keep each under 32 KiB. Add a harmless
unique phrase to `SYSTEM.md` so you can check the next turn loads the intended
project.

## 2. Verify one local conversation

Configure a model and credentials for Penguin. From the project directory, run
the following commands. Use `--port 8080` if port 18789 is occupied.

```bash
penguin daemon start
penguin daemon status --json
penguin daemon dashboard
penguin daemon chat "Summarize the shared project conventions" --json
```

Check the project address and agent list in the dashboard. Save the returned
`session_id`. Change the test phrase and send a second prompt with
`penguin daemon chat --resume SESSION_ID "What changed in the conventions?"`.
Confirm the change is visible and the session contains both turns. For a long
existing discussion, bring a reviewed summary into a new conversation. Leave
sensitive history in its original store.

## 3. Bring over skills

For an instruction-only skill, copy its directory under `~/.penguin/skills/`.
Make sure `SKILL.md` has a lowercase slug in `name` and a short `description`
in its YAML frontmatter. Then run `penguin skill doctor` and `penguin skill list`.

If a skill depends on executable tools, use `penguin skill create NAME` and port
the handler into `tools/`. List the tools in `skill.yml` and implement
`register(tool_manager)` in the package root. Review the code and dependencies,
install the local directory with `penguin skill install PATH`, and restart the
daemon. See [Python skill packages](./skills.md#python-skill-packages) for an example.

## 4. Move a heartbeat

Run the new prompt once by hand before scheduling. Pick a read-only check first.
Convert local clock times to UTC and account for daylight-saving changes. An
interval such as `--every 1800` runs every 30 minutes.

```bash
penguin schedule add review-check "List overdue reviews. Make no changes." \
  --every 1800 --offset 30 --timeout 300 --session SESSION_ID
penguin schedule list
penguin schedule runs review-check
```

Replace `SESSION_ID` with the stored Penguin conversation ID. A run starts
with a fresh history and can append its result to that conversation. Put the
context needed to perform the check in the job prompt or shared workspace.
Check both `status` and `delivery_status` in the
[Run history](./gateway.md#inspect-a-scheduled-run). If delivery is `unknown`,
check the destination before repeating a send.
Use `--cron "0 9 * * 1-5"` for 09:00 UTC on weekdays in place of `--every`.
If both runtimes could send messages or change external state, disable the
old schedule before enabling the replacement.

## 5. Cut over a channel

A local webhook relay can translate upstream messages to `{"text":"..."}`.
Keep platform-specific signature verification, bot filtering, sender allowlists
and deduplication in that relay. Assign separate thread IDs per conversation.
Use a dedicated webhook credential. For a trusted tool client, enable MCP and
connect to the daemon's authenticated `/mcp/` endpoint.

Verify a test message, the returned reply, its session and the activity feed
before moving normal traffic. For request formats and service setup, see
[Run the Penguin daemon](./gateway.md).

## Roll back

Remove the trial job with `penguin schedule remove review-check`, stop the
daemon, and route traffic back to the original runtime. If you enabled a user
service, disable it through the same service manager. Re-enable the original
schedule only after confirming the Penguin job has stopped. Keep both sets of
logs and transcripts until you have verified delivery.
