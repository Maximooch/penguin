# Tool Manager

The **ToolManager** acts as a central registry and execution hub for all tools available to Penguin. Tools are defined with a name, description, and JSON input schema. Expensive components such as the `NotebookExecutor` or browser automation tools are loaded lazily only when first used, keeping startup times fast.

## Responsibilities

- Registering and describing available tools
- Providing a single `execute_tool(name, params)` entry point
- Managing lazy initialization of optional subsystems (notebook, browser, etc.)
- Offering helper methods like `execute_code` or `perform_memory_search`

## Basic Usage

```python
from penguin.tools import ToolManager
from penguin.utils.log_error import log_error

config = {}
manager = ToolManager(config, log_error)

# Execute a grep search
result = manager.execute_tool("grep_search", {"pattern": "TODO"})
print(result)
```

The ToolManager is used throughout the core systems and by the `ActionExecutor` to run tools requested by the language model.

## Search files and current dialogue

`grep_search` treats `pattern` as a regular expression. The default
`scope="files"` searches source, configuration and documentation under the
active directory. It skips generated directories, dependency trees, nested
repositories, private workspace stores, links and files larger than 2 MiB.
Select a nested repository as the active directory to search it directly.

```python
manager.execute_tool("grep_search", {"pattern": "TODO", "scope": "files"})
manager.execute_tool("grep_search", {"pattern": "deadline", "scope": "conversation"})
manager.execute_tool("grep_search", {"pattern": "milestone", "scope": "both", "k": 8})
```

In an active session, `conversation` searches the current agent's visible user
and assistant dialogue, newest first. It excludes internal prompts and tool
output. A standalone manager can receive messages explicitly through
`add_message_to_search`. Use `conversation_search` and `conversation_open`
for saved sessions.

Each match reports its `source` and a bounded excerpt. File matches also carry
`path` and a one-based `line`. The default limit is five matches and the
maximum is 50. In `both` mode, files use the result budget first.
Legacy calls with `search_files=true` search files only, and `false` selects
the conversation. An explicit `scope` takes priority.

## Analyze a project

`analyze_project` inventories source files and readable lines by language.
Only Python files that parse successfully contribute to the separate syntax
tree metrics. Parser warnings and errors include a relative path and line
number when available.

```python
summary = manager.execute_tool("analyze_project", {"directory": "."})
report = manager.execute_tool("analyze_project", {"directory": "src", "format": "json"})
print(report["inventory"]["by_language"], report["python"]["files_analyzed"])
```

By default Git selects tracked and unignored files. If Git is unavailable,
the report identifies the fallback walk and its lack of Git ignore filtering.
Use `respect_gitignore=false` to request this walk directly. Generated
directories, private workspace stores and links stay excluded. To inspect a
nested repository, select its directory explicitly. `include_external=true`
also includes external imports and reference directories allowed by discovery.

The tool limits each source read to 2 MiB and each analysis to 10,000 source
files, including at most 2,000 Python files. Narrow the directory if a count
limit is exceeded. The JSON report includes `skipped` counts and up to 30
sample directories, plus `diagnostic_count` and up to 30 `diagnostics`.

## Inspect an edit result

`edit_file`, `apply_patch` and `write_file` still return their JSON result to
direct callers. Successful results include the unified diff. In the runtime,
`ToolResult.edit` holds a typed summary before the output is trimmed for
replay. The same fields appear in `structured_output` and the saved tool result.

| Field | Meaning |
| --- | --- |
| `changed_files` | Paths with committed content or existence changes, in plan order. |
| `diff_hashes` | SHA-256 of each file's UTF-8 unified diff, keyed by display path. |
| `diff_summary` | Counts of changed files, added lines and deleted lines. |
| `failure_reason` | A machine-readable failure code, or `null` on success. |

A failed attempt reports no confirmed changes. Check `rollback_incomplete`
before retrying because some paths may have changed. A timeout also leaves
the final state uncertain. Re-read affected paths before deciding how to proceed.

Missing or ambiguous text, mismatched patch context, Markdown validation
failures and stale file snapshots let the assistant correct an edit without
triggering the stale-loop guard. This applies only to turns made up entirely
of these failures. Normal run limits, cancellation and permission checks remain
in force. Penguin never replays a failed mutation automatically.

## Browser settings

Set these options in your user configuration. A project can disable browser
tools. It cannot opt into a browser, redirect its connection or change the
ownership file. Move any existing project-local setup to your user settings.

```yaml
browser:
  backend: auto
  harness:
    enabled: true
    use_real_chrome: true
    domain_skills: false
    screenshot_max_dim: 1800
```

- `auto` prefers browser-harness on Python 3.11+ when installed. Install the
  local source checkout into the environment running Penguin. PyDoll is in
  the `penguin-ai[browser]` extra and works on Python 3.10.
- `harness` selects only the local Chrome tools. `pydoll` selects the separate
  PyDoll tools. A failed action never switches browsers. PyDoll shares one
  browser in a process, so use a separate local process for each user.
- `disabled` hides actions and blocks direct dispatch. `browser_status` can
  still explain the setting without attaching. Either `enabled: false` or
  `use_real_chrome: false` under `harness` also prevents a Chrome attachment.

The `browser_status` tool can start a local daemon and read the current tab.
Only use it with permission to attach to that Chrome profile. Set
`include_page: false` to omit page details. If debugging is denied, review
Chrome's local connection prompt at `chrome://inspect/#remote-debugging`.
For an identity mismatch, return to the original session and agent and check
`BU_NAME`. Never enter credentials or perform a sensitive action without
explicit approval. Domain skills require `domain_skills: true`.
Overrides `cdp_url` and `cdp_ws` accept credential-free loopback endpoints
with a port. Cloud daemons, raw CDP and arbitrary harness scripts are
unsupported. Real Chrome permission prompts require manual verification.

## Bound browser navigation

`browser_open_tab` accepts a load timeout and a total wall-clock deadline in
seconds. Both must be positive and finite. The load timeout defaults to 15
seconds, and the total deadline defaults to the same value.

```python
result = manager.execute_tool(
    "browser_open_tab",
    {"url": "https://example.com", "timeout": 10, "operation_timeout": 20},
)
```

The total covers queueing, the shared browser lock, startup, navigation and
page inspection. `wait=false` skips the load wait. The total still applies.
Install browser-harness into Penguin's Python environment so isolated workers
can import it. A checkout supplied only through `PYTHONPATH` is ignored.

A timeout returns `status="error"`, `error="timeout"`, `phase`, both timeout
values, `elapsed_seconds`, and a `next_step`. If available, `target_id` and
`page_info` identify the new tab. Inspect `browser_page_info` or
`browser_harness_screenshot` before opening another tab. Changing timeouts and
retrying can leave duplicate tabs.

Cancellation and deadline expiry stop the active worker and its process tree.
A daemon that completed startup remains available to its owner. A navigation
already sent to Chrome may still complete. Use `browser_cleanup` to retire
a Penguin-owned daemon when finished.

## Lazy Loading Design

`ToolManager` avoids importing heavy dependencies until they are actually needed. Properties such as `notebook_executor`, `perplexity_provider`, or the browser tools are initialized on first access. Each property checks an internal flag and constructs the component only once, keeping startup time and memory usage low.
