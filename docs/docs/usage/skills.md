---
sidebar_position: 6
---

# Agent Skills

Penguin discovers reusable instructions from local folders. The
[daemon](./gateway.md) can also load Python tools from packages you explicitly install.

Skills are based on the portable Agent Skills convention: each skill is a directory with a required `SKILL.md` file containing YAML frontmatter plus Markdown instructions.

```text
my-skill/
├── SKILL.md      # required: frontmatter + instructions
├── scripts/      # optional helper scripts
├── references/   # optional detailed docs
└── assets/       # optional templates/resources
```

## Current Status

Implemented so far:

- Local skill discovery from configured user/project scan paths
- `SKILL.md` frontmatter validation
- Compact skill catalog loading as `MessageCategory.CONTEXT`
- Explicit skill activation through runtime tools
- Activated skill content loaded as `MessageCategory.CONTEXT`
- Per-session activation dedupe
- CLI commands for listing, inspecting, activating, and diagnosing skills
- Scaffolding, local and public HTTPS Git installation, and removal of Python skill packages
- Manifest validation and tool registration at daemon startup

Not implemented yet:

- Web API skill endpoints
- TUI skill panel/actions
- Skill eval runner
- Automatic skill-trigger heuristics

## Skill File Format

A minimal valid skill:

```markdown
---
name: csv-cleanup
description: Clean, validate, and summarize CSV files.
---

# CSV Cleanup

Use this skill when the user asks to clean or analyze CSV data.

1. Inspect the CSV headers.
2. Check for missing values and inconsistent types.
3. Produce a cleaned output file and a short summary.
```

Required frontmatter fields:

| Field | Notes |
|---|---|
| `name` | Stable skill identifier. Use a lowercase slug such as `csv-cleanup`. |
| `description` | Short catalog description used to help decide when the skill is relevant. |

Optional frontmatter fields may be preserved as metadata. `allowed-tools`, when present, is treated as advisory metadata only; it does not bypass Penguin's normal tool permissions.

## Python skill packages

Create a package, review its source, then install it. The scaffold includes a working
echo tool. Choose a lowercase name of up to 64 letters, digits and hyphens, with a
letter or digit at each end.

```bash
penguin skill create garden-notes
penguin skill install ./penguin-skill-garden-notes
penguin skill list --json
```

```text
penguin-skill-garden-notes/
├── SKILL.md
├── skill.yml
├── __init__.py
├── requirements.txt
└── tools/
    ├── __init__.py
    └── echo.py
```

The manifest name must match the `SKILL.md` frontmatter. List every tool once.

```yaml
name: garden-notes
version: "0.1.0"
author: Local developer
tools:
  - skill_garden_notes_echo
```

Registration makes a tool discoverable. It grants no permission to run it.
Hosts that deny unclassified tools need an explicit operation classification
for each reviewed handler. A package's `mutates_state` or `requires_approval`
flags cannot override host policy. Unclassified handlers are denied in
read-only requests, including webhook turns.

The root `__init__.py` defines `register(tool_manager)`. Import your handlers
with package-relative imports. Each handler receives the tool arguments and the
execution context. The supplied registration object stages `ToolSpec` declarations
until the tool names match the manifest. Built-in names, existing aliases,
`mcp__` names, and new aliases are unavailable to packages.

```python
from penguin.tools.spec_registry import ToolSpec
from .tools.echo import echo


def register(tool_manager) -> None:
    """Register the tool declared in skill.yml."""
    tool_manager.register_tool_spec(
        ToolSpec(
            name="skill_garden_notes_echo",
            description="Repeat the supplied text.",
            input_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            handler=echo,
            mutates_state=False,
            requires_approval=False,
        )
    )
```

For a public repository with the package at its root, pass its HTTPS Git URL to
`penguin skill install`. This fetches its current default branch. To review and pin
a particular revision, check it out first and install the reviewed local directory.
The installer copies the three required root files, optional `requirements.txt`
and Python files under `tools/`. It rejects linked files and limits each package
to 256 files and 8 MiB. It never runs installation hooks or installs dependencies.
Review any requirements and add them to the environment that runs Penguin. For
example, a `uv tool` installation can use `uv tool install --with DEPENDENCY penguin-ai`.

By default the installer uses `~/.penguin/skills/`. With `--project` it uses
`.penguin/skills/` under the project root. Project discovery also requires
`skills.trust_project_skills: true` in configuration. Restart the daemon after
installing or removing Python packages. Check `penguin daemon logs` for packages
skipped at startup. Activation of the Markdown instructions remains a separate step.

```bash
penguin skill remove garden-notes
```

Use the same `--project` flag for removal if you used it for installation.
Existing folders are never overwritten. A local receipt in
`~/.penguin/installed-skills/` records the approved installation path and content
digest. If files have changed, Penguin skips registration and refuses automatic
removal. Preserve your edits and move the changed installation out of the skill
directory before installing a reviewed copy.

## Manual installation of instructions

Copy instruction-only skills into a local skill directory.

```bash
# User-level skills
mkdir -p ~/.penguin/skills
cp -R ./my-skill ~/.penguin/skills/my-skill

# Project-level skills
mkdir -p .penguin/skills
cp -R ./my-skill .penguin/skills/my-skill
```

Project skills are intentionally trust-sensitive. Penguin should not treat arbitrary repository-owned instructions as trusted just because a folder exists. Enable or trust project skill loading deliberately in configuration when using project-local skills.

## CLI Commands

Skills are exposed through the headless CLI command group:

```bash
# List discovered skills and diagnostics
penguin-cli skill list
penguin-cli skill list --json

# Show full SKILL.md content for a discovered skill
penguin-cli skill show csv-cleanup
penguin-cli skill show csv-cleanup --json

# Activate a skill for the current runtime session
penguin-cli skill activate csv-cleanup
penguin-cli skill activate csv-cleanup --show-content
penguin-cli skill activate csv-cleanup --json

# Validate discovered skill directories and show install guidance
penguin-cli skill doctor
penguin-cli skill doctor --json
```

The default `penguin` launcher now routes the `skill` subcommand to the headless CLI path, so `penguin skill list` also works. For scripts, prefer `penguin-cli` because it is explicitly non-interactive.

## Runtime Behavior

At startup/session initialization, Penguin loads a compact skill catalog into conversation context when valid skills are found. The catalog contains the skill names, descriptions, sources, and paths. It does **not** load full instruction bodies.

When a skill is activated, Penguin renders structured content similar to:

```xml
<skill_content name="csv-cleanup">
...
</skill_content>
<skill_resources>
...
</skill_resources>
```

That rendered activation is added as a `MessageCategory.CONTEXT` message with skill metadata. Skills are not loaded as system prompts and do not outrank Penguin's system instructions.

Penguin's context window manager uses category-based truncation. Since skills are `CONTEXT`, old skill catalog/activation messages can be truncated under normal `CONTEXT` pressure. That is intentional for the MVP; future work may add richer observability or a reserved `CONTEXT` sub-budget if real usage proves it is needed.

## Tool Interface

The runtime exposes two model-callable tools:

| Tool | Purpose |
|---|---|
| `list_skills` | Return the current skill catalog and validation diagnostics. |
| `activate_skill` | Load a named skill into the active session as `CONTEXT`. |

Activation is explicit and deduped per session. Re-activating the same skill returns an `already_active` style result instead of repeatedly appending duplicate context.

## Diagnostics

Invalid skills are not silently ignored. Parser/discovery diagnostics include severity, code, source, path, and message. Use:

```bash
penguin-cli skill doctor
```

to inspect malformed frontmatter, invalid names, missing required fields, collisions, and ignored project skills.

## Security Notes

**Only install Python code you trust.** An explicitly installed Python package
executes with the daemon user's privileges when imported. The digest check
detects later edits. It cannot assess the safety of the code you approved.

- Do not auto-trust project skills from arbitrary repositories.
- Treat `allowed-tools` as a hint, not an authorization bypass.
- Scripts inside skill folders still need to go through Penguin's normal command/file/network permission model.
- Copying a folder containing `SKILL.md` permits instruction discovery only. Executable Python tools require explicit installation.

## Planned Interfaces

### Web API

Planned endpoints:

- `GET /api/v1/skills` for compact catalog and diagnostics
- `GET /api/v1/skills/{name}` for full `SKILL.md` inspection without activation
- `POST /api/v1/skills/{name}/activate` to load skill content into a session as `CONTEXT`

### TUI

Planned TUI work:

- Skills catalog panel
- Invalid skill diagnostics display
- Explicit activation action
- Active/already-active status per session
- Manual install guidance

The TUI should not auto-activate a skill merely because the user selected it. Activation should remain explicit.
