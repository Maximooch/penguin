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

## Lazy Loading Design

`ToolManager` avoids importing heavy dependencies until they are actually needed. Properties such as `notebook_executor`, `perplexity_provider`, or the browser tools are initialized on first access. Each property checks an internal flag and constructs the component only once, keeping startup time and memory usage low.
