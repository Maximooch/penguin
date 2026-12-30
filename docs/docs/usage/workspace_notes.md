# Workspace notes

Penguin can load local notes into an interactive Engine turn. This feature is
off by default. It reads from `~/.penguin/workspace/` in the operator's home
directory. Keep this folder and the user configuration outside project and
workspace directories writable by tools.

## Enable a workspace and model

Add this section to the user configuration in
`$XDG_CONFIG_HOME/penguin/config.yml` (normally `~/.config/penguin/config.yml`)
or `%APPDATA%\penguin\config.yml` on Windows. Use a canonical absolute path
for the workspace. Copy the provider, model ID and optional API base from the
runtime you want to receive the notes.

```yaml
workspace_bootstrap:
  workspace: /home/alex/penguin_workspace
  provider: ollama
  model: my-local-model
  api_base: http://127.0.0.1:11434/v1
  memory_sessions:
    - session_abc123
```

Omit `api_base` when the model uses its provider default. Omit
`memory_sessions` to keep private memory out of all requests. A project's
config, command-line config override and session metadata cannot opt in.
Requests for a different workspace, model, provider or endpoint omit the notes.

## Add the files you need

| File | Purpose |
|---|---|
| `SYSTEM.md` | Default persona and preferences |
| `agents/<agent_id>.md` | Replace the default persona for that agent |
| `CONTEXT.md` | Workspace and project background |
| `TOOLS.md` | Usage notes for available tools |
| `MEMORY.md` | Private notes for named main sessions on the default agent and model |

The files are optional UTF-8 text. Use at most 16 KiB per file and 48 KiB
for the combined prompt including formatting. Unsafe links, junctions,
oversized files and malformed inputs cause the turn to omit the notes.
Edits take effect on the next turn. The notes cannot authorize tools or
override policy.

The CLI and authenticated local chat clients using a startup token or session
on loopback can use this feature. Unauthenticated clients, Link assignments
and other service credentials receive no notes. Child agents and project
task prompts never inherit the parent's private memory. An embedding can
opt into an interactive turn explicitly.

```python
from penguin.prompt.workspace import workspace_session

with workspace_session():
    result = await core.process("What should I focus on?", conversation_id=session_id)
```

The selected model receives these notes in its request. Penguin leaves the
stored transcript and shared system prompt unchanged. A model may still quote
the notes in a saved reply. Keep credentials and material unsuitable for that
provider out of the files.
