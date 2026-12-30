---
sidebar_position: 3
---

# Configuring Penguin

Penguin can be configured through environment variables and YAML configuration files. This guide documents the configuration surface that the code actually reads: core model settings, project/workspace paths, security, prompt composition, output style, diagnostics, theme, tools, and the web server.

Simplest way is to run `penguin config setup`.

## Configuration Architecture

Penguin uses a two-tier configuration system:

1. **Startup Configuration** (Immutable): Loaded from environment variables and YAML files at startup
2. **Runtime Configuration** (Mutable): Can be changed dynamically during operation without restart (`RuntimeConfig`, observer pattern)

### Configuration Precedence

YAML configuration is merged from multiple locations. Precedence is **lowest → highest**:

| # | Source | Location |
| --- | --- | --- |
| 1 | Package default | `penguin/config.yml` (inside the installed package) |
| 2 | Dev repo default | `<repo_root>/penguin/config.yml` (read once if it matches the package file) |
| 3 | User config | `~/.config/penguin/config.yml` (or `%APPDATA%/penguin/config.yml`) |
| 4 | Project config | `<project_root>/.penguin/config.yml` |
| 5 | Project local overrides | `<project_root>/.penguin/settings.local.yml` |
| 6 | Explicit override | `PENGUIN_CONFIG_PATH` (highest single-file override) |

Higher layers normally override lower ones. Security lists merge additively.
Automatically discovered project files can add denied paths or require more
approvals. Only trusted configuration can expand allowed paths. The rules for
[project roots](#project-management-configuration) also apply to local overrides.

`/config set <key> <value>` writes to the project scope
(`.penguin/settings.local.yml`); `/config --global set <key> <value>` writes to
the user config (`~/.config/penguin/config.yml`).

### Runtime Configuration

The `RuntimeConfig` system allows you to change critical settings while the server is running:

- **Project Root**: The directory where your code/project lives (typically a git repository)
- **Workspace Root**: The Penguin workspace directory (for conversations, notes, memory)
- **Execution Mode**: Where file operations target (`project` or `workspace`)

**Key Features:**
- ✅ Changes take effect immediately without restart
- ✅ Observer pattern ensures all components stay synchronized
- ✅ Validated to prevent invalid configurations
- ✅ Accessible via CLI commands or Web API

**Example: Dynamic Configuration via Web API**
```bash
# Get current configuration
curl http://127.0.0.1:9000/api/v1/system/config

# Change project root
curl -X POST http://127.0.0.1:9000/api/v1/system/config/project-root \
  -H "Content-Type: application/json" \
  -d '{"path": "/Users/you/new-project"}'

# Switch execution mode
curl -X POST http://127.0.0.1:9000/api/v1/system/config/execution-mode \
  -H "Content-Type: application/json" \
  -d '{"path": "project"}'
```

See [Runtime Configuration API](api_reference/api_server.md#runtime-configuration-management) for full API documentation.

## Prompt Composition

Penguin composes its system prompt from independent layers rather than treating
personality, task intent, permissions, and response formatting as one “mode”:

1. **Penguin Soul** — stable identity, character, and strategic counsel.
2. **Operating contract** — permissions, truthful completion, and runtime rules.
3. **Work mode** — the current intent: build, plan, review, research, or chat.
4. **Quality overlays** — optional product, rigorous-systems, or complexity focus.
5. **Response style** — presentation only; it does not change task intent.

Runtime capabilities remain separate and enforceable. Prompt text may describe
a recommended capability profile, but it cannot grant tools or permissions.

```yaml
prompt:
  work_mode: build
  personality:
    profile: penguin
    # Optional user-owned preferences stored in local configuration.
    overlay: ""
  quality_overlays: []
```

| Work mode | Use it for | Recommended capability |
| --- | --- | --- |
| `build` | Implement and verify workspace changes. | `full` |
| `plan` | Produce an actionable plan without modifying the workspace. | `read_only` |
| `review` | Find actionable issues without applying fixes. | `read_only` |
| `research` | Gather and synthesize primary evidence. | `read_only` |
| `chat` | Explain and advise from available conversation context. | `no_tools` |

Quality overlays do not create new task modes. `product` asks for complete
user-facing states, `rigorous` strengthens systems/invariant analysis, and
`complexity_review` performs a Ponytail-inspired delete-list review.

The old `prompt.mode` names remain supported as compatibility presets. For
example, `product` maps to work mode `build` plus the product overlay, while
`terse` maps to build mode plus minimal personality and plain response style.
New configuration should use the orthogonal fields above.

### Per-session prompts

Python callers can render a prompt without a running core.

```python
from penguin.system_prompt import PromptComposition, render_prompt

settings = PromptComposition(work_mode="review", output_style="plain")
rendered = render_prompt(settings)
print(rendered.fingerprint)
for section in rendered.sections:
    print(section.name, section.source, section.estimated_tokens)
```

`core.prompt_composition` and `core.get_rendered_prompt()` return immutable
snapshots for the active conversation, agent and authenticated caller. Use
`set_prompt_mode`, `set_work_mode`, `set_output_style` or `set_system_prompt` to
change the next turn. Changes live in the core process. Set persistent defaults
in configuration. New agents and model clients start with the installation
defaults in `core.system_prompt`. A legacy `get_builder()` call returns an
independent builder with the current task's compatibility defaults.

Fingerprints cover the rendered UTF-8 bytes. Section estimates use four bytes
per token for diagnostics. The context window manager separately budgets the
actual request. Avoid logging `rendered.text` or personality preferences.

Each Engine turn on an initialized core adds a small `<runtime_facts>` block
before the latest user content in a detached request. It includes the local
timestamp with UTC offset, operating system, architecture, Penguin version,
recognized provider and model names, and known token limits. The provider and
model see these facts. Tool calls and retries in the same turn reuse them.
The transcript retains the original user content. Paths, hostnames, session
identifiers, credentials and permission decisions stay outside the block.

Prompt settings do not create default execution limits. An unconfigured goal
still continues until completion, interruption, required input, or a real
external/runtime failure. Configured token, iteration, and time limits remain
explicit runtime contracts.

## Git Attribution Prompt

Penguin includes a commit-attribution reminder by default. It asks the agent to
add this trailer when it creates a commit:

```text
Co-authored-by: penguin-agent[bot] <penguin-agent[bot]@users.noreply.github.com>
```

This is prompt guidance only: it does not alter Git identity, rewrite existing
commits, or guarantee attribution for arbitrary shell commands. Disable the
reminder locally or per project with:

```yaml
git:
  attribution:
    prompt: false
```

For example, `/config --global set git.attribution.prompt false` persists the
setting in the user configuration. Restart Penguin or begin a new runtime for
the changed prompt to take effect.

## Configuration Methods

### 1. Environment Variables

Environment variables take precedence over YAML for the keys they cover. The
package loads `.env` files from the working directory, project root, and the
user config directory (`~/.config/penguin/.env`).

A personal desktop can use the [native credential store](usage/desktop_credentials.md).
Install the `keyring` extra and set `PENGUIN_AUTH_CREDENTIAL_BACKEND=keyring`
in the launching process. The default `file` backend stays separate and
existing files are never migrated automatically.

**Provider API keys**

Set a key for the provider you intend to use. Local inference can work
without a key.

```bash
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
GOOGLE_API_KEY=...
OPENROUTER_API_KEY=...
DEEPSEEK_API_KEY=...
```

Additional provider keys are read as `<PROVIDER_UPPERCASE>_API_KEY`; see
`penguin/core_runtime/model_runtime.py` and `penguin/setup/wizard.py` for the
supported set.

**Model selection and behavior:**

```bash
PENGUIN_DEFAULT_MODEL=openai/gpt-5.5        # Default model id
PENGUIN_DEFAULT_PROVIDER=openrouter          # Default provider
PENGUIN_CLIENT_PREFERENCE=openrouter         # native | litellm | openrouter | link
PENGUIN_MODEL=openai/gpt-5.5                 # Legacy fallback model id
PENGUIN_PROVIDER=openrouter                  # Legacy fallback provider
PENGUIN_TEMPERATURE=0.7
PENGUIN_MAX_OUTPUT_TOKENS=4000
PENGUIN_MAX_TOKENS=4000                      # Deprecated alias for PENGUIN_MAX_OUTPUT_TOKENS
PENGUIN_MAX_HISTORY_TOKENS=200000
PENGUIN_MAX_CONTEXT_WINDOW_TOKENS=200000
PENGUIN_CONTEXT_WINDOW=200000                # Deprecated alias for PENGUIN_MAX_CONTEXT_WINDOW_TOKENS
PENGUIN_CONTEXT_SAFETY_FRACTION=0.85
PENGUIN_STREAMING_ENABLED=true
PENGUIN_USE_RESPONSES_API=true
PENGUIN_INTERRUPT_ON_ACTION=true
PENGUIN_VISION_ENABLED=true
PENGUIN_REASONING_ENABLED=true
PENGUIN_REASONING_EFFORT=high
PENGUIN_REASONING_MAX_TOKENS=8000
PENGUIN_REASONING_EXCLUDE=false
PENGUIN_OPENAI_SERVICE_TIER=auto             # auto | default | flex | priority | ultrafast
```

**Paths and runtime roots:**

```bash
PENGUIN_CONFIG_PATH=/path/to/config.yml      # Highest-precedence config override
PENGUIN_ROOT=/path/to/data                   # Data root when installed (site-packages)
PENGUIN_CWD=...
PENGUIN_PROJECT_ROOT=/path/to/project        # Initial project root (runtime-configurable)
PENGUIN_WORKSPACE=/path/to/workspace         # Initial workspace root (runtime-configurable)
PENGUIN_WRITE_ROOT=project                   # Initial execution mode: project | workspace
PENGUIN_CACHE_DIR=/path/to/cache
PENGUIN_OPENCODE_DIR=...
PENGUIN_TUI_BIN_PATH=...
PENGUIN_TUI_CACHE_DIR=...
PENGUIN_TUI_LAUNCH_MODE=...
PENGUIN_TUI_PROFILE=...
PENGUIN_SOURCE_ROOT=...
```

**Security and behavior:**

```bash
PENGUIN_YOLO=true                            # Disable permission checks (use with caution)
PENGUIN_DEBUG=true                           # Debug logging
PENGUIN_LOG_LEVEL=INFO
PENGUIN_LOG_CONTEXT_PREVIEWS=true
PENGUIN_TELEMETRY=false
NO_COLOR=true                                # Disable ANSI color output
```

**Web server** (see below for details):

```bash
HOST=127.0.0.1
PORT=9000
PENGUIN_AUTH_ENABLED=true
PENGUIN_API_KEYS=replace-me
PENGUIN_JWT_SECRET=replace-me
PENGUIN_JWT_ALGORITHM=HS256
PENGUIN_JWT_EXPIRATION_HOURS=24
PENGUIN_PUBLIC_ENDPOINTS=/api/v1/integrations/github/webhook
PENGUIN_CORS_ORIGINS=https://penguin.example.com
PENGUIN_ALLOW_INSECURE_NO_AUTH=false
PENGUIN_MAX_UPLOAD_BYTES=26214400 # 25 MiB per image; multipart overhead is capped separately
PENGUIN_MAX_CONCURRENT_TASKS=4
PENGUIN_MAX_DIFF_LINES=5000
PENGUIN_MAX_FILES_PER_REVIEW=50
PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS=600
GITHUB_WEBHOOK_SECRET=replace-me
```

### 2. YAML Configuration File

Create a `config.yml` for advanced configuration. The following example
shows the main settings. For smaller, tested fragments, see the
[recommended models](./recommended-models.md).

```yaml
# --- Model ---
model:
  default: openai/gpt-5.5        # Default model id
  provider: openrouter           # openai | anthropic | openrouter | google | ...
  client_preference: openrouter  # native | litellm | openrouter | link
  max_output_tokens: 8192
  streaming_enabled: true
  vision_enabled: true

# --- Per-model overrides (resolved by LLMModelConfig.for_model) ---
model_configs:
  openai/gpt-5.5:
    max_output_tokens: 8192
    provider: openrouter
    client_preference: openrouter

# --- Provider base URL ---
api:
  base_url: null   # Optional global API base URL

# --- Project and workspace ---
project:
  root_strategy: git-root   # 'git-root' (default) or 'cwd'
  additional_directories:   # Additional allowed directories for security
    - /path/to/extra/dir

workspace:
  path: penguin_workspace
  create_dirs:
    - conversations
    - memory_db
    - logs
    - notes
    - projects
    - context

defaults:
  write_root: project   # Default execution mode: 'project' (set to workspace to isolate)

# --- Context loading ---
context:
  additional_paths: []
  allowed_load_paths:
    - ./
  autoload_project_docs: true
  load_from_project: true
  project_context:
    retrieval: selective  # selective | eager | off
    autoload_budget: 0.10
    max_tokens: 4096
  scratchpad_dir: context

# --- Security ---
security:
  mode: workspace        # read_only | workspace | full
  enabled: true
  allowed_paths: []      # Merged additively across config layers
  denied_paths:          # Merged additively
    - .env
    - .env.*
    - '**/*.pem'
    - '**/*.key'
    - '**/*secret*'
    - '**/*credential*'
  require_approval:      # Merged additively
    - filesystem.delete
    - git.push
    - git.force

  # Optional audit logging
  audit:
    enabled: true
    log_file: ".penguin/permission_audit.log"
    categories:
      filesystem: all
      process: ask_and_deny
      network: deny_only
      git: ask_and_deny
      memory: off
    max_memory_entries: 1000
    include_context: false

# --- Per-agent personas (multi-agent mode) ---
agents:
  reviewer:
    description: Code reviewer - read-only quality and security analysis
    system_prompt: '...'
    model:
      model: anthropic/claude-haiku-5.5
      provider: openrouter
      client_preference: openrouter
      max_output_tokens: 4096
    permissions:
      mode: read_only
    default_tools:
      - enhanced_read
      - list_files_filtered
      - search
    shared_context_window_max_tokens: 60000

# --- Output / reply style ---
output:
  prompt_style: steps_final   # steps_final | plain | json_guided | explanatory
  show_tool_results: true

# --- Diagnostics ---
# Set these in user configuration. Project YAML can only disable diagnostics.
diagnostics:
  enabled: false
  # A diagnostic value only. Request limits come from the selected model.
  max_context_tokens: 400000
  log_to_file: false
  log_path: null

# --- Performance ---
performance:
  fast_startup: false

# --- Tools ---
tools:
  enabled: true
  allow_file_operations: true
  allow_web_access: true
  allow_code_execution: true

# --- TUI theme ---
theme:
  colors:
    assistant: '#5F87FF'
    banner: 'bold #00D7FF'
    code_border: 'dim #5F87FF'
    context: dim
    diff_add: green
    diff_remove: red
    error: red
    penguin_name: '#5F87FF'
    reasoning: dim white
    system: yellow
    tool: magenta
    user: cyan

# --- CLI display (optional; read by penguin/cli/ui.py) ---
cli:
  display:
    style: minimal            # minimal | compact | standard | detailed | streaming
    consolidate_system_messages: true
    hide_internal_markers: true
    hide_tool_results: true
    max_blank_lines: 2
    deduplicate_messages: true
    show_timestamps: true
    show_metadata: false
```

## Local memory

Memory tools are enabled when these sections are omitted. The first memory
operation opens a local SQLite full-text database under the active workspace.
The default settings require no embedding model or network request.

```yaml
tools:
  allow_memory_tools: true
memory:
  enabled: true
  provider: sqlite
  providers:
    sqlite:
      enable_fts: true
      enable_embeddings: false
```

Set `memory.enabled: false` to disable the provider or
`tools.allow_memory_tools: false` to hide and block the memory tools.
Use YAML booleans. Project files can disable memory. Only trusted user or
explicit configuration can select a provider, set a custom storage path or
enable embeddings. Existing databases stay in place when you change providers.
See [memory storage and access](system/memory-system.md) for scope, indexing
and the effect of credential changes.

Model credentials and web deployment options have their own configuration
paths. The legacy `logging:`, `providers:`, `web:`, `paths:` and
`project.storage` or `project.execution` examples do not configure them.

## Project references

Penguin selects project references at the start of each user turn. Automatic
excerpts share at most 10% of the remaining input budget and 4,096 tokens by
default. Explicit attachments use the category allowance first. Tool calls
reuse the selected excerpts. The next user turn can pick up file changes.

Use `context.project_context.retrieval: off` to disable automatic document
reads. Explicit attachments still work. `selective` ranks passages by overlap
with the latest user message. `eager` considers every eligible passage within
the same limits. Project settings may turn off automatic reads. Configure
increases and opt-ins in your user settings.

With `autoload_project_docs` enabled, Penguin checks `PENGUIN.md`, `AGENTS.md`,
then `README.md` in the approved project and workspace. It uses the first
available document. Set `load_from_project: false` to use the workspace alone.
You can nominate additional documents in the workspace's
`context/context_config.yml`.

```yaml
core_files:
  - architecture/runtime.md
  - tasks/current.md
```

Names are relative to the context directory. Default discovery excludes
archives, journals, cached docs, backups, generated logs and session dumps.
For history, select `context/archive/` as the search root or attach an exact
document such as `context/archive/plans/old-plan.md`. The same read and root
checks apply. See [project references](./system/context-window.md#project-references)
for file types, limits and retention.

## Optional history summaries

Penguin keeps history summaries off by default. Turning them on allows an
additional **billable request** containing older dialogue and bounded tool
previews. Set this in your user configuration. Project files can disable
summaries but cannot enable them or select a model.

```yaml
context:
  summarize:
    enabled: true
    trigger: 0.55
    target: 0.35
    model: null
    max_input_tokens: 12000
    max_output_tokens: 1200
    min_savings: 0.20
    retry_after_messages: 8
    timeout_seconds: 30
```

At the start of a user turn, Penguin considers a summary when estimated
history reaches `trigger` times the input budget remaining after the fixed
prompt and tool schemas. It selects complete middle turns toward the smaller
`target` fraction, subject to the separate summary input and output limits.
The proposed reference must save at least `min_savings` of the space it
replaces. The default cooldown requires eight additional messages before
another attempt on unchanged history.

Leave `model` null to use the active model. An explicit identifier selects
another model on the same provider and endpoint. Use a model that can return
structured JSON. Available routes include OpenRouter, native Anthropic and
foreground OpenAI API-key requests over HTTP. Link billing contexts, OAuth,
background and persistent reasoning, unsupported clients, and tasks with
explicit token limits or OpenAI spending limits skip the extra call.
The original transcript remains intact. See
[history summaries](./system/context-window.md#history-summaries)
for failure behavior and cache scope.

## Context budgets

Penguin trims the model-facing history by message category and recency. The
default `balanced` strategy caps estimated input at the smaller of 70% of the
model window and 48,000 tokens. A smaller provider window or history limit
still applies. This setting leaves `diagnostics.max_context_tokens` and the
model's output limit unchanged.

| Strategy | Input ceiling | Absolute target | Tool output share |
| --- | ---: | ---: | ---: |
| `speed` | 45% | 24,000 | 5% |
| `balanced` | 70% | 48,000 | 5% |
| `coherence` | 85% | 96,000 | 5% |
| `archival` | 85% | None | 20% |

Set `context.strategy: archival` to use the earlier category shares and
fraction. Settings in the same section override individual preset values.
For example, this configuration limits history to half of the model window
and disables the absolute target.

```yaml
context:
  strategy: balanced
  ceiling: 0.50
  target_prompt_tokens: null
  budgets:
    system: 0.10
    project_context: 0.25
    dialog_recent: 0.60
    tool_outputs: 0.05
```

The four shares must total at most 1. System instructions stay in the
request. If they alone exceed the budget, Penguin stops before submission.
Model-specific `context_window` and `max_history_tokens` values take
precedence over the corresponding settings under `model`.

Penguin reserves room for the system prompt, mode instructions and tool
schemas before selecting history. The latest user request stays in the
packet. If those fixed costs and the request cannot fit, reduce the input
or select a larger budget. The estimate includes replayed OpenRouter
reasoning blocks and tool arguments. Provider billing counts can differ
from this local estimate.

### Tool output limits

The following settings show the `balanced` defaults.

```yaml
context:
  tool_outputs:
    old_result_policy: digest
    protect_recent_tokens: 8000
    max_old_result_chars: 1000
    max_turn_chars: 32000
```

* `max_turn_chars` limits the combined text of a batch of tool replies.
  Short replies keep their text and larger replies share the remaining
  characters. Set it to `null` to disable the batch cap. Separate per-tool
  limits still apply.
* `protect_recent_tokens` keeps the newest complete batches within this
  token allowance outside the historical tool-output share. The overall
  input limit still applies. Set it to zero to disable this exception.
* `old_result_policy` accepts `keep`, `digest`, `artifact_only`, or
  `placeholder`. A digest keeps bounded excerpts, selected diagnostic
  lines and a recovery handle. The two reference-only options omit the
  old result text. `max_old_result_chars` bounds each historical preview.
  Both character limits accept integers of at least 128.
* `speed` protects 4,000 recent tokens, caps historical previews at 512
  characters and allows 16,000 characters per batch. `coherence` protects
  16,000 recent tokens. `archival` keeps historical results and disables
  the batch cap by default.

These previews are deterministic and require no extra model call. A
shortened result carries a `read_ref` handle for that session and agent.
A very small budget can produce one ordered reference for the whole
batch. The original conversation and tool records are preserved. When
an existing per-tool limit has already written a full artifact, Penguin
checks its content hash before restoring a handle after a restart. Use
`read_file` for a file path, subject to the session's file permissions.

Within a user turn, new notes and tool replies follow the existing
prefix. New system instructions, edits, model changes, and token or
image limits can cause a fresh selection. The `cwm.packet` log records
the input estimate, schema cost, category costs and shortened reply count.

## Output Formatting

Penguin’s assistant reply style is configurable and separate from the CLI’s program output format. Use this to choose how the assistant structures its messages in the TUI and interactive sessions.

### YAML (project or user config)

```yaml
output:
  # One of: steps_final (default) | plain | json_guided | explanatory
  prompt_style: steps_final
```

Styles:
- steps_final: Keeps the “Plan / Steps” collapsible details block and a clear “Final” section.
- plain: Concise, well-structured answers without a collapsible steps block.
- json_guided: Assistant includes a concise JSON summary for structure (e.g., fields like type, answer, next_steps), and places larger code snippets in fenced code blocks.
- explanatory: Cohesive educational prose with the conclusion, reasoning, examples, and tradeoffs.

Note: This controls the assistant’s reply style. It does not change the CLI non-interactive output, which is controlled by `--output-format` (see below).

### TUI Commands

- `/output style get` — show the current style
- `/output style set steps_final|plain|json_guided|explanatory` — change the style at runtime

To persist as default:

```text
/config set output.prompt_style "plain"          # project-local
/config --global set output.prompt_style "plain" # user config
```

### CLI Non-Interactive vs. Reply Style

In non-interactive mode (`-p/--prompt`), you can select the program output format:

```bash
penguin -p "…" --output-format text|json|stream-json
```

- `--output-format` affects how the CLI prints its final response object (useful for scripting).
- `output.prompt_style` affects how the assistant structures its messages (Steps + Final, plain, JSON-guided) during interactive sessions or when rendering assistant content.

## Model Provider Configuration

Select a startup route with `model.default`, `model.provider` and
`model.client_preference`. A named `model_configs` entry can supply limits
for that model or serve as a persona's `model.id`. Set up credentials
separately. The [model catalog](./recommended-models.md) includes complete
single-model and team fragments.

```yaml
model:
  default: openai/gpt-5.5
  provider: openrouter
  client_preference: openrouter

model_configs:
  anthropic/claude-sonnet-5.6:
    provider: openrouter
    client_preference: openrouter
    max_output_tokens: 8192
```

The resolved model config is produced by
`penguin.llm.model_config.ModelConfig.for_model()`, which consults the
environment variables listed above, the `model:` block, and `model_configs:`.
Use `penguin config test-routing` to debug provider/model routing.

### Modal Endpoints and Model APIs

Penguin calls an existing [Modal Endpoint](https://modal.com/docs/guide/endpoints)
or [Model API](https://modal.com/docs/guide/model-apis) through Chat Completions.
Create the service in Modal first. An Endpoint uses dedicated capacity. A shared
Model API bills by token. Switching between them requires an explicit choice.

Use a [Proxy Token](https://modal.com/docs/guide/webhook-proxy-auth) with
access to the service's environment. Supply both `MODAL_PROXY_TOKEN_ID` and
`MODAL_PROXY_TOKEN_SECRET` through the launching process or save a complete
Modal credential through the provider API. Penguin sends the pair in
`Modal-Key` and `Modal-Secret` over HTTPS. A workspace token, a generic API
key or one half of the pair cannot authenticate a request.

| Setting | Dedicated Endpoint | Shared Model API |
| --- | --- | --- |
| `MODAL_AUTH_MODE` | `proxy_token` (default) | `shared_api` |
| `MODAL_ENDPOINT` | Your Endpoint URL, such as `https://demo.us-west.modal.direct` | Your region's inference gateway, such as `https://inference.us-west.modal.direct/v1` |
| `MODAL_MODEL` | Leave unset | The dashboard hostname, such as `demo.us-west.modal.direct` |
| `model.default` | Your deployment's exact model name | The same hostname as `MODAL_MODEL` |

For example, replace the demonstration hostname in this shared configuration
with the [hostname and region from the Modal dashboard](https://modal.com/docs/guide/endpoint-integrations).

```yaml
model:
  provider: modal
  client_preference: native
  default: demo.us-west.modal.direct
```

For a saved credential, use `type: modal` with `endpoint`, `tokenId` and
`tokenSecret`. Shared mode also requires `authMode: shared_api` and
`model` set to the dashboard hostname. Existing dedicated credentials
continue to work. If you previously set only `api_base` in YAML, set
`MODAL_ENDPOINT` in the process as well. An explicit `api_base` must match
the authorized endpoint. The only optional path suffix is `/v1`.

Penguin ignores automatically loaded `.env` entries for Modal. A partial
process configuration prevents fallback to a saved selection. Redirects
and ambient proxies are disabled. A project cannot redirect these tokens
by setting `api_base` or substituting a different shared model.

### Local inference

Run setup on the machine hosting Penguin. A loopback address points to that
machine. In Docker, WSL, Codespaces or remote SSH it may point to a different
environment from the terminal displaying Penguin.

From a source checkout, list the models installed on the local Ollama server.
Choose an exact tag returned by discovery, preserving capitalization and any
namespace. A local connection requires no API key.

```bash
uv run python -m penguin.llm.local_setup ollama --discover
uv run python -m penguin.llm.local_setup ollama --model "<exact-tag>"
uv run penguin-cli --model "ollama/<exact-tag>" --prompt "Hello"
```

The saved endpoint takes precedence over `OLLAMA_HOST`, then
`http://localhost:11434`. The server must answer the
[version probe](https://docs.ollama.com/api-reference/get-version) and
[model listing](https://docs.ollama.com/api/tags). Chat uses the native
[Ollama HTTP protocol](https://docs.ollama.com/api/chat). The local path skips
cloud-tagged models. Penguin cannot control forwarding inside a server you
choose, so verify its configuration if all inference must remain on device.

For an OpenAI-compatible server such as LM Studio, llama.cpp, vLLM or MLX,
use `local` and specify the API root that serves `GET /models` and
`POST /chat/completions`. The default is `http://localhost:1234/v1` and
`PENGUIN_LOCAL_ENDPOINT` supplies a fallback when no endpoint has been saved.
The server must support ordinary Chat Completions JSON or streaming SSE with
usage enabled. Both local paths currently support text and omit native tool
schemas, vision and reasoning controls.

```bash
uv run python -m penguin.llm.local_setup local --endpoint http://localhost:1234/v1 --discover
uv run penguin-cli --model "local/<exact-id>" --prompt "Hello"
```

The user-owned file `~/.config/penguin/providers/local.json` stores endpoints
and selected model tags. Selecting a tag there sets the provider's preferred
model without changing the active provider for other sessions. To set a
startup default, configure `model.provider` and `model.default` in your user
config. A local selection never inherits cloud API keys or a generic API base.

#### Trusted remote servers

**Remote servers receive your prompts and workspace context.** Review the
address before approving it. Non-loopback targets require `--trust-remote`.
Unencrypted remote HTTP additionally requires `--trust-plaintext` and cannot
use a bearer credential. Prefer HTTPS. Redirects and ambient HTTP proxies are
disabled. Re-select the model after changing servers.

```bash
uv run python -m penguin.llm.local_setup ollama --endpoint https://models.example.org --trust-remote --discover
uv run python -m penguin.llm.local_setup ollama --token --discover
uv run python -m penguin.llm.local_setup ollama --remove-token
```

The optional `--token` prompt saves a bearer token through Penguin's provider
credential store, bound to that specific endpoint. Protect the credential file
as a secret. Removing a token preserves the endpoint and model selection.
For [hosted Ollama](https://docs.ollama.com/quickstart), explicitly choose
`ollama_cloud`, which uses a separate bearer token and the fixed
`https://ollama.com` server.

```bash
uv run python -m penguin.llm.local_setup ollama_cloud --trust-remote --token --discover
```

#### Discovery API

Clients can open `GET /provider/{providerID}/local` to probe a saved target
or request `POST /provider/{providerID}/local/refresh` to bypass the cache.
These routes accept only a provider ID. Endpoint setup stays on the backend
host. Successful discovery is cached for 30 seconds and failures for three
seconds. No background polling is required.

`GET /provider` and `GET /config/providers` expose the cached model list and
the `local` object. It reports the destination, warnings, and independent
`configured`, `detected`, `authorized`, `ready` and `selected` flags. An empty
server is connected and needs a model installed. An unreachable server needs
an address check or restart. A model limit of zero means the server did not
advertise that limit. Send `PATCH /config` with a provider-qualified model ID
to switch the active runtime. A freshly discovered tag is saved with its
endpoint. If the server stops or changes, refresh before selecting again.

### OpenAI Responses options

Penguin sends a stable, hashed `prompt_cache_key` on native OpenAI and
ChatGPT subscription requests when a session or conversation ID is available.
Independent sessions use different keys. Custom compatible endpoints receive
no automatic cache key.

Set `verbosity` in an individual OpenAI entry under `model_configs` to
`low`, `medium`, or `high`. The selected model must advertise
`supports_verbosity`. Native API key users can supply the model's documented
capabilities in that same entry. The authenticated Codex catalog supplies
these flags for subscription models.

```yaml
model_configs:
  gpt-5.5:
    provider: openai
    client_preference: native
    verbosity: medium
```

A per-request `text.verbosity` or `verbosity` overrides this setting, which
overrides the model's advertised default. A structured output schema uses
`text.format` on its own. A model that disables reasoning summaries still
receives its configured reasoning effort.

Penguin requests parallel calls only when the model advertises support,
the local scheduler permits concurrency, and every offered tool is a
read-only function. Set `PENGUIN_PARALLEL_TOOLS=0` to disable this.
The provider list exposes advertised speed tiers through
`options.service_tiers`. Choosing a faster tier remains explicit.

### Anthropic stream timeouts

The native Anthropic client allows 5 seconds to connect and 10 seconds each
to acquire a connection or write a request. Non-streaming requests retain a
600-second read timeout. For streams, Penguin waits up to 600 seconds for
response headers, each new provider event, or final message metadata.
Keepalives do not reset this timer. A stream can run for as long as the
provider keeps making progress. Time spent delivering chunks to a callback
does not count against the provider.

Set `PENGUIN_ANTHROPIC_STREAM_CHUNK_TIMEOUT_SECONDS` to a positive, finite
number of seconds to change the idle limit. Invalid values use 600 seconds.
An idle stream closes with a timeout error. Automatic retries stop once
Penguin has delivered assistant text or observed a tool call.

## Project Management Configuration

```yaml
project:
  root_strategy: git-root   # or 'cwd'
  additional_directories:
    - /path/to/extra/dir
```

Set `project.root_strategy`, `project.additional_directories`, and
`context.additional_paths` in your user config or a file you select with
`PENGUIN_CONFIG_PATH`. The default `git-root` strategy locates the nearest
enclosing repository. Use `cwd` to keep the starting directory as the root.
Additional directories apply to guarded project or workspace helpers.
Restricted sessions retain their own approved directories.

After upgrading, move any of these settings from `.penguin/config.yml` or
`.penguin/settings.local.yml` to your user config. For example,
`/config --global add project.additional_directories "/opt/shared"` adds a
trusted project directory. Review each directory first because the global
setting applies across projects.

A repository may choose an in-project workspace if you have not selected
one. For example, these entries can live together in `.penguin/config.yml`.

```yaml
workspace:
  path: .penguin/data
defaults:
  write_root: workspace
```

The path is relative to the repository root. Penguin resolves links and
checks containment against the repository and any narrower project root.
A project file can select workspace mode only alongside a valid contained
workspace in that file. User-selected roots and write modes take priority.
To use an external workspace, select it in user settings or export
`PENGUIN_WORKSPACE` in the launching process. Automatically loaded `.env`
files cannot change root selection or `PENGUIN_WRITE_ROOT`.
See [RuntimeConfig](api_reference/runtime_config.md) for the complete order
and per-request behavior.

## Security Configuration

Penguin includes a comprehensive permission system that controls what operations the AI agent can perform. See [Security & Permissions](advanced/security.md) for full documentation.

### Security Modes

```yaml
security:
  # Security mode: read_only, workspace, or full
  mode: workspace

  # Additional allowed paths in user settings
  allowed_paths:
    - /path/to/shared/resources

  # Explicitly denied paths (always blocked, merged additively)
  denied_paths:
    - ~/.ssh
    - ~/.aws
    - /etc

  # Operations requiring user approval before execution
  require_approval:
    - filesystem.delete
    - git.push
    - git.force
```

Permission checks start enabled. YAML and automatically loaded `.env` files
cannot disable them. Only `PENGUIN_YOLO=true` in the launching process opts
out. Project configuration can select `read_only`, add denied paths and
require additional approvals. Broader modes and additional allowed paths
belong in user settings.

For structured file tools, `denied_paths` covers reads, writes and directory
contents in all three modes. Relative rules apply under project and workspace
roots. An absolute path or a home-relative path such as `~/.ssh` covers its
descendants. A name without a directory component matches at any depth.
Penguin checks the requested path and its resolved destination. See
[sensitive path protection](advanced/security.md#sensitive-path-protection)
for defaults, examples and limitations.

**Mode Descriptions:**
- `read_only`: Agent can only read files, no modifications allowed
- `workspace`: Operations restricted to workspace and project directories (default)
- `full`: Minimal restrictions, use with caution in trusted environments

### Multi-Agent Permissions

Per-agent permission restrictions live under `agents:` (Phase 1+
configuration surface, loaded by `Config.load_config`):

```yaml
agents:
  code-reviewer:
    description: "Code Review Expert"
    permissions:
      mode: read_only
    default_tools:
      - filesystem.read
      - memory.read
```

## Advanced Configuration

### Custom Tool Configuration

```yaml
tools:
  enabled: true
  allow_file_operations: true
  allow_web_access: true
  allow_code_execution: true
```

### Performance Tuning

```yaml
performance:
  fast_startup: false
```

## Configuration Troubleshooting

**Common Issues:**

1. **Configuration not loading**: Check YAML syntax and file permissions; run `penguin config check` and `penguin config debug` for diagnostics.
2. **API connection errors**: Verify API keys are set in the environment or user-level `.env`; run `penguin config test-routing`.
3. **Wrong model or provider being used**: Check `model.default`, `model.provider`, and any `model_configs` entry for the model id; env vars (`PENGUIN_DEFAULT_MODEL`, `PENGUIN_DEFAULT_PROVIDER`) override YAML.
4. **Project vs workspace write targets**: Check `defaults.write_root` and `PENGUIN_WRITE_ROOT`; change at runtime via `RuntimeConfig` or the Web API (`/api/v1/system/config/execution-mode`).
5. **Web interface not accessible**: Check `HOST`/`PORT` bind and auth settings (see below).

For detailed debugging, run `penguin config debug` or set `PENGUIN_DEBUG=true`.

## Web Server Configuration Notes

The web server is configured **entirely via environment variables** — there is
no `web:` YAML section. Key settings:

- `HOST` / `PORT` — bind address and port (default `127.0.0.1:9000`)
- `PENGUIN_AUTH_ENABLED` — protects HTTP and protected WebSocket endpoints
- `PENGUIN_API_KEYS` — accepted header-based API keys
- `PENGUIN_JWT_SECRET` / `PENGUIN_JWT_ALGORITHM` / `PENGUIN_JWT_EXPIRATION_HOURS` — session tokens
- `PENGUIN_PUBLIC_ENDPOINTS` — routes exposed without auth when needed
- `PENGUIN_ALLOW_INSECURE_NO_AUTH=true` — bypasses the startup block on non-local bind without auth
- `PENGUIN_CORS_ORIGINS` — explicit CORS allowlist (a small dev allowlist is used when unset, not `*`)
- `PENGUIN_MAX_UPLOAD_BYTES` — server-side upload cap
- `PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS` sets ignored delivery retention in seconds. Actionable receipts do not expire automatically.
- `GITHUB_WEBHOOK_SECRET` and `GITHUB_REPOSITORY` configure the signed GitHub webhook in the server process.
- `PENGUIN_WEB_REDIS_URL` and `PENGUIN_WEB_REDIS_SCOPE` enable optional [shared replay protection](usage/github_contributions.md#shared-replay-protection). Set `PENGUIN_WEB_REDIS_USERNAME` and `PENGUIN_WEB_REDIS_PASSWORD_FILE` for an authenticated connection.
- `FORWARDED_ALLOW_IPS` lists trusted proxy IPs or CIDRs. The default ignores forwarding headers.
- `PENGUIN_WEB_RATE_AUTH_PER_MINUTE` defaults to 60 failed credential checks per peer. Optional [user and route windows](usage/web_interface.md#request-limits) use the same Redis deployment when configured.

### Recommended deployment defaults

#### Local development

```bash
PENGUIN_AUTH_ENABLED=false
HOST=127.0.0.1
PORT=9000
```

#### Exposed deployment

```bash
PENGUIN_AUTH_ENABLED=true
PENGUIN_API_KEYS=replace-me
PENGUIN_CORS_ORIGINS=https://penguin.example.com
HOST=0.0.0.0
PORT=9000
```

#### GitHub webhooks with auth enabled

```bash
PENGUIN_AUTH_ENABLED=true
PENGUIN_API_KEYS=replace-me
PENGUIN_PUBLIC_ENDPOINTS=/api/v1/integrations/github/webhook
GITHUB_WEBHOOK_SECRET=replace-me
HOST=0.0.0.0
PORT=9000
```

Environment variables are the preferred credential path for provider secrets in headless/server/container usage. Legacy plaintext JSON credential persistence remains compatibility fallback only.

## Configuration Validation

Penguin validates required workspace configuration on launch (see `penguin
config check` and the startup completeness check in `penguin/cli/cli.py`). A
workspace-only configuration with no model connected is valid; you can run
`penguin config setup` to connect a model later. There is no hard startup
validation of API keys, paths, or resource limits beyond the completeness
check — runtime errors surface as warnings and in `penguin config debug`.
