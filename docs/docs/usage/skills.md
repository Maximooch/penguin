---
sidebar_position: 6
---

# Agent Skills

Penguin includes an initial Agent Skills runtime for discovering reusable instruction bundles from local folders and loading selected skills into a conversation.

Skills are based on the portable Agent Skills convention: each skill is a directory with a required `SKILL.md` file containing YAML frontmatter plus Markdown instructions.

```text
my-skill/
├── SKILL.md      # required: frontmatter + instructions
├── scripts/      # optional helper scripts
├── references/   # optional detailed docs
└── assets/       # optional templates/resources
```

## Discovery and trust

Penguin loads skill names and descriptions into conversation context, then
loads a skill's instructions only on activation. Each session tracks its own
activations. Configure discovery in your user configuration file.

```yaml
skills:
  enabled: true
  trust_project_skills: false
  include_bundled: true
  packages: []
  max_scan_depth: 6
  max_skill_dirs: 2000
  scan_paths:
    user: ["~/.penguin/skills", "~/.agents/skills", "~/.claude/skills"]
    project: [".penguin/skills", ".agents/skills"]
```

Set `trust_project_skills: true` in the user file to opt into instructions
from checked-out projects. This setting applies across projects. Keep it off
if you work with untrusted repositories. A project cannot enable trust, add
a Python package or label its own skill directories as user or bundled roots.

Relative user paths start in your home directory. Relative bundled paths start
in the installed Penguin package. Project paths must stay under the active
project, even if a caller supplies an absolute path. Project-authored paths
must be relative. Use real YAML booleans, static paths and lists of up to 64
entries. Environment-variable expansion, parent traversal, network paths,
linked manifests and redirected scan directories are rejected. The maximum
depth can be set from 0 to 32, and the candidate limit from 1 to 10,000.

The first valid name wins, in order of user, bundled, approved Python packages,
then trusted project paths. Within one directory Penguin visits shallow paths
first and sorts siblings by name. A manifest is limited to 256 KiB. Frontmatter
is limited to 16,384 characters and cannot use YAML anchors or aliases.

### Included skills

The standard package includes four optional skills. Only their catalog entries
load automatically. Set `skills.include_bundled: false` to disable them all.

| Name | Use it for |
| --- | --- |
| `git` | Review staged changes, prepare a commit or resolve conflicts |
| `testing` | Reproduce failures, design deterministic tests or diagnose flaky runs |
| `documentation` | Write and verify guides, references or migration instructions |
| `browser` | Inspect a browser session using the tools available to your agent |

For example, `penguin skill show testing` previews the instructions without
activating them. A user skill with the same name takes precedence.

### Python distribution metadata

A wheel can declare a static skill directory in its `pyproject.toml`.

```toml
[project.entry-points."penguin.skills"]
csv-cleanup = "example_pack.skills.csv_cleanup"

[tool.setuptools.package-data]
example_pack = ["skills/csv_cleanup/SKILL.md"]
```

Include the manifest as package data, with `name: csv-cleanup`. After installing
the reviewed wheel in Penguin's environment, add its distribution name under
`skills.packages`, for example `packages: [example-pack]`. Penguin checks the
wheel's installed file list and reads the manifest in place. Discovery never
calls `EntryPoint.load()`. Callable entry points, archives and editable source
trees outside the environment's package directories are unsupported.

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

Optional frontmatter fields are preserved as metadata. `allowed-tools` is a
list of tool names that the author expects to use. It neither grants access
nor changes the active agent's permissions.

## Create, install and remove user skills

Use the local CLI to manage `~/.penguin/skills/<name>/`. These commands do
not start a model, execute package code or update project configuration.
Creating a skill writes an editable manifest. Installing copies the reviewed
files into a new directory. Both commands refuse to replace an existing name.

```bash
penguin skill create csv-cleanup --description "Check a CSV before import"
penguin skill install ./local-skill --preview
penguin skill install ./local-skill
penguin skill install ./skills.tar.gz --subdir packages/reporting --preview
penguin skill doctor
penguin skill remove csv-cleanup
```

Review the manifest and resources before installation. Preview lists filenames,
static warnings and a SHA-256 digest without writing anything. For a local
directory the digest covers sorted relative names, file sizes and bytes. For
an archive it covers the original file. A local bundle with script warnings
requires the skill name at an interactive prompt or a reviewed digest supplied
with `--sha256`. Doctor flags scripts, executable resources and possible process,
network, credential, dynamic evaluation or file deletion operations. Static
checks can miss unsafe code and can also flag harmless text.

Install accepts a local directory, ZIP, TAR or gzipped TAR. Select one manifest
with `--subdir` when the source contains several skills. Penguin rejects links,
special files, protected resources, nested manifests and ambiguous paths. The
source may contain up to 512 entries, with 2 MiB per file and 12 MiB of total
file content. Archives and decompressed TAR streams are capped at 16 MiB.

Removal first verifies a ZIP backup under `~/.penguin/removed-skills/`. The CLI
prints the restore command. Removal applies only to an ordinary user directory
whose manifest and directory names match. Resolve extra ignored directories,
links or other unsupported content manually before retrying. A removed package
cannot be reactivated from an old catalog. Existing conversation history keeps
text already sent. Use `list_skills` with `refresh: true` to discover new skills
in a running session.

### GitHub imports

At a local interactive terminal, select a public HTTPS repository and prefer
a reviewed commit for `--ref`. Without a revision GitHub serves `HEAD`.

```bash
penguin skill install https://github.com/OWNER/REPO --ref COMMIT --preview
penguin skill install https://github.com/OWNER/REPO --ref COMMIT --sha256 DIGEST
```

Compare the digest against the archive you reviewed. The digest binds the
downloaded bytes and does not attest to the publisher's identity. Penguin
fetches the repository ZIP directly from GitHub's codeload service without
credentials, redirects, environment proxies or Git hooks. After matching the
digest it asks you to type the exact `OWNER/REPO`. Every remote install requires
this confirmation. Project settings, model tools and the web API cannot initiate
an install.

You can also copy a reviewed skill directory into a configured local folder.
Enable project discovery only after reviewing the project instructions.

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

Penguin places skill names, descriptions and sources in a compact catalog.
Activating one skill adds its instructions and a bounded list of resource names.
Both are external text in the `CONTEXT` category. Their model-facing role is
`user`, including when replaying older transcripts that tagged skills as system
messages. They follow the same priority and token limits as other context.

The model request can omit older instructions under context pressure while the
saved transcript keeps them. Check `list_skills` for `needs_reactivation` and
activate a relevant skill again. Explicit reactivation replaces the omitted
entry once. It never forces an oversized skill into a request or reserves extra
tokens. A skill already present in the request returns `already_active`.
Activating with `load_into_context: false` returns the rendered text without
adding a context message. A later activation can still load it.

## Tool Interface

The runtime exposes two model-callable tools:

| Tool | Purpose |
|---|---|
| `list_skills` | Return the current skill catalog and validation diagnostics. |
| `activate_skill` | Load a named skill into the active session as `CONTEXT`. |

Activation is scoped to the selected conversation. A supplied session ID must
match the active request and transcript. A replaced conversation or cancelled
Engine request cannot receive late activation writes.

## Diagnostics

Invalid skills are not silently ignored. Parser/discovery diagnostics include severity, code, source, path, and message. Use:

```bash
penguin-cli skill doctor
```

to inspect malformed frontmatter, invalid names, missing required fields, collisions, and ignored project skills.

## Security notes

Review instructions before trusting a new source. Activating a skill loads
text and a bounded list of resources. It never executes scripts. Any command,
file access or other action still passes through the corresponding tool's
permission checks.

## Web API

- `GET /api/v1/skills` returns the catalog and diagnostics.
- `GET /api/v1/skills/{name}` inspects a skill without activating it.
- `POST /api/v1/skills/{name}/activate` loads context into a session.
- `POST /api/v1/skills/{name}/deactivate` removes its active context.

### TUI

Planned TUI work:

- Skills catalog panel
- Invalid skill diagnostics display
- Explicit activation action
- Active/already-active status per session
- Manual install guidance

The TUI should not auto-activate a skill merely because the user selected it. Activation should remain explicit.
