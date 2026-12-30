"""Built-in Penguin tool schema definitions extracted from ``tool_manager.py``.

Pure static schema declarations with zero runtime side effects. Loaded once
by ``ToolManager._define_tool_schemas()`` and bridged into ``ToolSpecRegistry``.
"""

from __future__ import annotations

from typing import Any, Dict, List

from penguin.multi.policy import AGENT_CONTROL_TOOLS
from penguin.tools.core.todo_tools import get_todo_tool_schemas
from penguin.tools.editing.registry import (
    get_edit_tool_public_names,
    get_edit_tool_schemas,
)
from penguin.tools.runtime import ORDERED_TOOL_BATCH_NAME

__all__ = ["build_builtin_tool_schemas"]


def build_builtin_tool_schemas() -> List[Dict[str, Any]]:
    """Define tool schemas without any initialization - pure schema definitions."""
    read_only_permissions = {
        "mutates_state": False,
        "requires_approval": False,
        "parallel_safe": True,
        "risk": "low",
    }
    schemas = [
        {
            "name": "create_folder",
            "description": "Create a new folder at the specified path. Use this when you need to create a new directory in the project structure.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path where the folder should be created",
                    }
                },
                "required": ["path"],
            },
        },
        {
            "name": "finish_response",
            "description": "Signal that your response is complete. Call when you've answered the user and have no more actions to take. This stops the response loop. Do not pass summary text here; provide the final answer in normal assistant content before calling this tool.",
            "input_schema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
        *get_todo_tool_schemas(),
        {
            "name": "list_skills",
            "description": "List discovered Agent Skills and discovery diagnostics. Use this before activating a skill when you need task-specific instructions.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "refresh": {
                        "type": "boolean",
                        "description": "Refresh skill discovery from disk before listing (default: false)",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Optional session id for active-skill state. Defaults to the current conversation session.",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "activate_skill",
            "description": "Load full instructions for a discovered Agent Skill as CONTEXT. Activation is deduped per session.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The skill name to activate",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Optional session id for activation dedupe; defaults to current session",
                    },
                    "load_into_context": {
                        "type": "boolean",
                        "description": "Add activated skill content to the conversation as CONTEXT (default: true)",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "finish_task",
            "description": "Signal that you believe the task objective is achieved. The task will be marked for human review (not auto-completed). Call this in task/autonomous mode when done.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Summary of what was accomplished. This becomes the review note.",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["done", "partial", "blocked"],
                        "description": "Completion status: done (objective met), partial (some progress), blocked (cannot proceed).",
                    },
                },
                "required": ["status"],
            },
        },
        # Deprecated: kept for backward compatibility
        {
            "name": "task_completed",
            "description": "DEPRECATED: Use finish_task instead. Signals task completion.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "A concise summary of what was accomplished.",
                    }
                },
                "required": [],
            },
        },
        {
            "name": "patch_files",
            "description": "Patch multiple files atomically. Prefer a structured JSON operations array; legacy raw patch content remains supported temporarily.",
            "aliases": ["multiedit_apply", "multiedit"],
            "input_schema": {
                "type": "object",
                "properties": {
                    "apply": {
                        "type": "boolean",
                        "description": "Apply changes now (default: false for dry-run)",
                    },
                    "backup": {
                        "type": "boolean",
                        "description": "Default backup behavior for structured operations (default: true)",
                    },
                    "operations": {
                        "type": "array",
                        "description": "Canonical structured edit operations for multi-file patching",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": "Target file path",
                                },
                                "operation": {
                                    "type": "object",
                                    "description": "Canonical patch operation for this file",
                                },
                                "backup": {
                                    "type": "boolean",
                                    "description": "Optional per-operation backup override",
                                },
                            },
                            "required": ["path", "operation"],
                        },
                    },
                    "content": {
                        "type": "string",
                        "description": "Legacy multiedit/unified patch content kept temporarily for migration",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "create_file",
            "description": "Create a new UTF-8 file with optional content. Existing paths are refused. Use write_file for intentional replacement.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path where the file should be created",
                    },
                    "content": {
                        "type": "string",
                        "description": "The initial content of the file (optional)",
                    },
                },
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Write a file with optional backup support. Accepts full file content and uses the canonical edit contract.",
            "aliases": ["write_to_file", "enhanced_write"],
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path of the file to write to",
                    },
                    "content": {
                        "type": "string",
                        "description": "The full content to write to the file",
                    },
                    "backup": {
                        "type": "boolean",
                        "description": "Create backup of existing file (default: true)",
                    },
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "read_file",
            "description": "Enhanced file reading with options for line numbers and truncation. Always shows the exact path being read.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path of the file to read",
                    },
                    "show_line_numbers": {
                        "type": "boolean",
                        "description": "Show line numbers in output (default: false)",
                    },
                    "max_lines": {
                        "type": "integer",
                        "description": "Maximum number of lines to read (optional)",
                    },
                },
                "required": ["path"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "read_ref",
            "description": (
                "Read a slice or grep-filtered lines from a truncated tool "
                "output handle (ref_id) without re-running the original tool."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "handle": {
                        "type": "string",
                        "description": (
                            "The ref_id returned to this session and agent. "
                            "Use read_file for file paths."
                        ),
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Character offset to start reading from (default: 0).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum characters to return (default: 4000, max: 32000).",
                    },
                    "grep": {
                        "type": "string",
                        "description": "Optional regex/substring filter returning matching lines with line numbers.",
                    },
                },
                "required": ["handle"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "tool_search",
            "description": (
                "Search the full catalog of available Penguin and MCP tools "
                "by keyword and optionally activate matching tools for the "
                "current session."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Keywords to search tool names, descriptions, or parameters (e.g. 'browser', 'memory', 'subagent', 'mcp').",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum matching tools to return (default: 8).",
                    },
                    "activate": {
                        "type": "boolean",
                        "description": "Whether to activate matched tools in the active tool surface (default: true).",
                    },
                },
                "required": ["query"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "list_files",
            "description": "Enhanced file listing with filtering and grouping options. Automatically filters out clutter like .git, __pycache__, node_modules, etc. Always shows the exact path being listed.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path of the folder to list (default: current directory)",
                    },
                    "group_by_type": {
                        "type": "boolean",
                        "description": "Group files by type/extension (default: false)",
                    },
                    "show_hidden": {
                        "type": "boolean",
                        "description": "Show hidden files starting with . (default: false)",
                    },
                    "ignore_patterns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Additional patterns to ignore (beyond defaults)",
                    },
                },
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "add_declarative_note",
            "description": "Add a declarative memory note about the user, project, or workflow.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "The category of the note (e.g., 'user', 'project', 'workflow')",
                    },
                    "content": {
                        "type": "string",
                        "description": "The content of the note",
                    },
                },
                "required": ["category", "content"],
            },
        },
        {
            "name": "grep_search",
            "description": (
                "Search source files under the active directory by default. "
                "Select conversation for visible dialogue in the current session, "
                "or both for files followed by conversation matches."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "The search pattern (regex). Multiple patterns can be separated by '|'",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Maximum matches (1–50, default 5).",
                        "minimum": 1,
                        "maximum": 50,
                    },
                    "case_sensitive": {
                        "type": "boolean",
                        "description": "Whether the search should be case-sensitive (default: false)",
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["files", "conversation", "both"],
                        "default": "files",
                        "description": "Where to search. Defaults to files.",
                    },
                },
                "required": ["pattern"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "conversation_search",
            "description": "Search saved user and assistant messages in the local workspace. Returns ranked literal excerpts, match counts and message indices to open.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "description": "Maximum matches (1-30, default 10)"},
                    "agent_id": {"type": "string", "description": "Optional agent conversation directory"},
                    "session_id": {"type": "string", "description": "Optional session filter"},
                    "case_sensitive": {"type": "boolean"},
                    "date_from": {"type": "string", "description": "Inclusive ISO date or timestamp, UTC unless offset is supplied"},
                    "date_to": {"type": "string", "description": "Inclusive ISO date or timestamp, through the end of a UTC date"},
                    "roles": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["user", "assistant"]},
                        "description": "Limit results to selected dialog roles",
                    },
                },
                "required": ["query"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "conversation_open",
            "description": "Read a bounded slice of a saved session without switching sessions or writing to the archive. Use the session reference from conversation_search.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "agent_id": {"type": "string", "description": "Specify if the ID occurs in multiple agent archives"},
                    "message_start": {"type": "integer", "description": "First message index (default 0)"},
                    "message_end": {"type": "integer", "description": "Exclusive end of the message range"},
                    "around_message": {"type": "integer", "description": "Center on this search result index instead of supplying a range"},
                    "context_messages": {"type": "integer", "description": "Number of messages on each side of the center (0-14, default 5)"},
                    "include_metadata": {"type": "boolean", "description": "Include safe identifiers, title and dates (default true)"},
                    "limit": {"type": "integer", "description": "Maximum page size (1-30, default 10 for forward pages)"},
                },
                "required": ["session_id"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "memory_search",
            "description": "Search through conversation history and declarative memory using keyword and semantic matching.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The search query"},
                    "k": {
                        "type": "integer",
                        "description": "The number of results to return (default: 5)",
                    },
                    "memory_type": {
                        "type": "string",
                        "description": "Optional memory type filter",
                    },
                    "categories": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["query"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "code_execution",
            "description": "Execute a snippet of Python code.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "The Python code to execute",
                    }
                },
                "required": ["code"],
            },
        },
        {
            "name": "get_file_map",
            "description": "Get the current file map of the project structure. You can specify a subdirectory to get a partial map.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "directory": {
                        "type": "string",
                        "description": "The directory to map (optional, defaults to root project directory)",
                    }
                },
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "find_file",
            "description": "Enhanced file finding with pattern matching and filtering. Supports glob patterns like '*.py' or exact filenames. Always shows the search path being used.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "The pattern or name of the file to find (supports glob patterns)",
                    },
                    "search_path": {
                        "type": "string",
                        "description": "The path to start the search from (optional, defaults to root project directory)",
                    },
                    "include_hidden": {
                        "type": "boolean",
                        "description": "Include hidden files/directories (default: false)",
                    },
                    "file_type": {
                        "type": "string",
                        "enum": ["file", "directory"],
                        "description": "Filter by file type (optional)",
                    },
                },
                "required": ["filename"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "lint_python",
            "description": "Lint Python code or files using multiple linters (Flake8, Pylint, mypy, and Bandit).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "The Python code snippet, file path, or directory to lint",
                    },
                    "is_file": {
                        "type": "boolean",
                        "description": "Whether the target is a file/directory path (true) or a code snippet (false)",
                    },
                },
                "required": ["target", "is_file"],
            },
        },
        {
            "name": "execute_command",
            "description": "Run a command; return its result or a process_id to continue with process_poll. Yielding does not terminate the command.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "stdin": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Keep stdin open for process_write_stdin. "
                            "By default the command receives EOF."
                        ),
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "minimum": 0,
                        "description": "Optional termination deadline in seconds, separate from yielding",
                    },
                    "yield_time_ms": {
                        "type": "integer",
                        "default": 3000,
                        "minimum": 0,
                        "maximum": 60000,
                    },
                    "expected_long_running": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true when the command is intentionally long-running "
                            "(e.g. full test suite, build, server, or full-tree scan) "
                            "so the L1 stall watchdog stays advisory and never auto-aborts it."
                        ),
                    },
                    "max_chars": {
                        "type": "integer",
                        "default": 12000,
                        "minimum": 0,
                    },
                    "cwd": {"type": "string", "description": "Working directory"},
                    "env": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                    "command": {
                        "type": "string",
                        "description": "The shell command to execute",
                    },
                },
                "required": ["command"],
            },
        },
        {
            "name": "process_start",
            "description": "Start a persistent shell process for long-running commands. Use process_poll to read output and process_stop to stop it.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "stdin": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Keep stdin open for process_write_stdin. "
                            "By default the command receives EOF."
                        ),
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "minimum": 0,
                        "description": "Optional termination deadline in seconds, separate from yielding",
                    },
                    "expected_long_running": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true when starting an intentionally long-running process "
                            "(build, test suite, server) so L1 stall checks never auto-abort it."
                        ),
                    },
                    "command": {
                        "type": "string",
                        "description": "The shell command to run",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Optional working directory; defaults to the execution root",
                    },
                    "env": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Optional environment variable overrides",
                    },
                },
                "required": ["command"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "long_running": True,
                "streams_output": True,
                "risk": "high",
            },
        },
        {
            "name": "process_status",
            "description": "Inspect process lifecycle and exit code immediately without consuming output.",
            "input_schema": {
                "type": "object",
                "properties": {"process_id": {"type": "string"}},
                "required": ["process_id"],
            },
            "x-penguin-permissions": {
                "mutates_state": False,
                "requires_approval": False,
                "parallel_safe": False,
                "risk": "low",
            },
        },
        {
            "name": "process_poll",
            "description": "Poll a persistent process for bounded stdout/stderr output and current lifecycle state.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "since_sequence": {
                        "type": "integer",
                        "description": "Replay output after this cursor; omit to read new output automatically",
                    },
                    "wait_ms": {
                        "type": "integer",
                        "default": 5000,
                        "minimum": 0,
                        "maximum": 60000,
                        "description": "Wait for output or exit, up to this many milliseconds",
                    },
                    "max_chars": {
                        "type": "integer",
                        "default": 12000,
                        "description": "Maximum output characters to return",
                    },
                },
                "required": ["process_id"],
            },
            "x-penguin-permissions": {
                "mutates_state": False,
                "requires_approval": False,
                "parallel_safe": False,
                "long_running": False,
                "streams_output": True,
                "risk": "low",
            },
        },
        {
            "name": "process_write_stdin",
            "description": (
                "Write UTF-8 input with a deadline to a process launched "
                "with stdin=true. Reports accepted bytes on partial writes."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "text": {"type": "string"},
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 60000,
                        "default": 1000,
                        "description": "Write deadline, including queued writer time; does not terminate the process.",
                    },
                },
                "required": ["process_id", "text"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "medium",
            },
        },
        {
            "name": "process_stop",
            "description": "Stop a persistent process using terminate, interrupt, or kill.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "process_id": {"type": "string"},
                    "mode": {
                        "type": "string",
                        "enum": ["terminate", "interrupt", "kill"],
                        "default": "terminate",
                    },
                    "timeout": {"type": "number", "default": 2.0},
                },
                "required": ["process_id"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "medium",
            },
        },
        {
            "name": ORDERED_TOOL_BATCH_NAME,
            "description": (
                "Run multiple dependent tool calls strictly in order. Use "
                "this instead of parallel batching for mutating or ordered "
                "workflows; each child call goes through normal tool "
                "dispatch and permission checks."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "tool_uses": {
                        "type": "array",
                        "description": (
                            "Child calls to execute serially in listed order"
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "tool": {
                                    "type": "string",
                                    "description": "Registered child tool name",
                                },
                                "arguments": {
                                    "type": "object",
                                    "description": (
                                        "JSON object arguments for the child tool"
                                    ),
                                    "additionalProperties": True,
                                },
                            },
                            "required": ["tool", "arguments"],
                        },
                    },
                    "stop_on_error": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Stop after the first child error. Defaults to true."
                        ),
                    },
                },
                "required": ["tool_uses"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "high",
            },
        },
        {
            "name": "read_image",
            "description": "Load a local image file into the conversation as a multimodal image artifact. Use this for screenshots, diagrams, UI captures, and other image files.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path to an image file within allowed project/workspace roots",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Optional prompt/question to pair with the image",
                    },
                    "max_dim": {
                        "type": "integer",
                        "description": "Optional target max dimension hint for downstream image handling",
                    },
                },
                "required": ["path"],
            },
            "x-penguin-permissions": read_only_permissions,
        },
        {
            "name": "add_summary_note",
            "description": "Add a summary note for the current session.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "The category of the summary (e.g., 'session', 'conversation')",
                    },
                    "content": {
                        "type": "string",
                        "description": "The content of the summary",
                    },
                },
                "required": ["category", "content"],
            },
        },
        {
            "name": "perplexity_search",
            "description": "Perform a web search using Perplexity API to get up-to-date information or additional context.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The search query"},
                    "max_results": {
                        "type": "integer",
                        "description": "The maximum number of results to return (default: 5)",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "pydoll_browser_navigate",
            "description": "Navigate to a URL in the browser using PyDoll (no WebDriver required)",
            "input_schema": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full URL to navigate to",
                    }
                },
                "required": ["url"],
            },
        },
        {
            "name": "pydoll_browser_interact",
            "description": "Interact with page elements using PyDoll (no WebDriver required)",
            "input_schema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["click", "input", "submit"],
                    },
                    "selector": {"type": "string"},
                    "selector_type": {
                        "type": "string",
                        "enum": ["css", "xpath", "id", "class_name"],
                        "default": "css",
                    },
                    "text": {"type": "string", "optional": True},
                },
                "required": ["action", "selector"],
            },
        },
        {
            "name": "pydoll_browser_screenshot",
            "description": "Capture visible page content as image using PyDoll (no WebDriver required)",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "browser_status",
            "description": "Report browser-harness identity, ownership, dependency, connection, and optional page state for diagnostics.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "include_page": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include active page info when browser-harness can connect",
                    }
                },
            },
            "x-penguin-permissions": {
                "mutates_state": False,
                "requires_approval": False,
                "parallel_safe": True,
                "risk": "low",
            },
        },
        {
            "name": "browser_cleanup",
            "description": "Safely stop a browser-harness daemon. Defaults to Penguin-owned daemon records only.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "owned_only": {
                        "type": "boolean",
                        "default": True,
                        "description": "Only clean up daemons with persisted Penguin ownership records",
                    },
                    "force": {
                        "type": "boolean",
                        "default": False,
                        "description": "Allow non-owned cleanup when approval policy permits it",
                    },
                    "name": {
                        "type": "string",
                        "description": "Optional BU_NAME target; defaults to current execution context identity",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": False,
                        "description": "Report what would be cleaned without stopping the daemon",
                    },
                },
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "high",
            },
        },
        {
            "name": "browser_open_tab",
            "description": (
                "Open one browser-harness tab. After a timeout, inspect "
                "browser_page_info or browser_harness_screenshot before "
                "opening another tab. Do not retry by varying the timeout."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full URL to open"},
                    "wait": {"type": "boolean", "default": True},
                    "timeout": {
                        "type": "number",
                        "default": 15.0,
                        "description": "Positive load timeout in seconds.",
                    },
                    "operation_timeout": {
                        "type": "number",
                        "description": (
                            "Positive total seconds including setup and inspection. "
                            "Defaults to the load timeout."
                        ),
                    },
                },
                "required": ["url"],
            },
        },
        {
            "name": "browser_page_info",
            "description": "Return active browser-harness page URL, title, viewport, scroll position, and page size.",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "browser_harness_screenshot",
            "description": "Capture current browser-harness page as a PNG artifact/path suitable for multimodal follow-up.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "full": {
                        "type": "boolean",
                        "default": False,
                        "description": "Capture beyond viewport when supported",
                    },
                    "max_dim": {
                        "type": "integer",
                        "description": "Optional max image dimension for model-friendly screenshots",
                    },
                    "output_dir": {
                        "type": "string",
                        "description": "Optional screenshot output directory",
                    },
                },
            },
        },
        {
            "name": "browser_click",
            "description": "Click browser page coordinates through browser-harness. Mutates the attached real Chrome tab.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "button": {"type": "string", "default": "left"},
                    "clicks": {"type": "integer", "default": 1},
                    "return_page_info": {"type": "boolean", "default": True},
                },
                "required": ["x", "y"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "medium",
            },
        },
        {
            "name": "browser_type",
            "description": "Insert text into the active browser focus using browser-harness.",
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "medium",
            },
        },
        {
            "name": "browser_key",
            "description": "Press a key in the active browser tab using browser-harness.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "modifiers": {"type": "integer", "default": 0},
                },
                "required": ["key"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "medium",
            },
        },
        {
            "name": "browser_fill",
            "description": "Fill a DOM input selector using browser-harness framework-aware input events.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "selector": {"type": "string"},
                    "text": {"type": "string"},
                    "clear_first": {"type": "boolean", "default": True},
                    "timeout": {"type": "number", "default": 0.0},
                },
                "required": ["selector", "text"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "medium",
            },
        },
        {
            "name": "browser_wait",
            "description": "Wait for load, element, network idle, or sleep using browser-harness helpers.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["load", "element", "network_idle", "sleep"],
                        "default": "load",
                    },
                    "timeout": {"type": "number", "default": 15.0},
                    "selector": {"type": "string"},
                    "visible": {"type": "boolean", "default": False},
                    "idle_ms": {"type": "integer", "default": 500},
                    "seconds": {"type": "number"},
                },
            },
            "x-penguin-permissions": {
                "mutates_state": False,
                "requires_approval": False,
                "parallel_safe": False,
                "risk": "low",
            },
        },
        {
            "name": "browser_js",
            "description": "Evaluate JavaScript in the active browser tab. Use for inspection first; avoid state-changing scripts unless approved.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "expression": {"type": "string"},
                    "target_id": {"type": "string"},
                },
                "required": ["expression"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "high",
            },
        },
        {
            "name": "browser_list_tabs",
            "description": "List browser-harness visible tabs and current tab metadata.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "include_chrome": {"type": "boolean", "default": False}
                },
            },
            "x-penguin-permissions": {
                "mutates_state": False,
                "requires_approval": False,
                "parallel_safe": False,
                "risk": "low",
            },
        },
        {
            "name": "browser_switch_tab",
            "description": "Switch browser-harness control to a tab target_id from browser_list_tabs.",
            "input_schema": {
                "type": "object",
                "properties": {"target_id": {"type": "string"}},
                "required": ["target_id"],
            },
            "x-penguin-permissions": {
                "mutates_state": True,
                "requires_approval": True,
                "parallel_safe": False,
                "risk": "medium",
            },
        },
        {
            "name": "pydoll_browser_scroll",
            "description": "Scroll the page or an element using PyDoll.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["to", "by", "element", "page"],
                    },
                    "to": {
                        "type": "string",
                        "enum": [
                            "top",
                            "bottom",
                            "up",
                            "down",
                            "home",
                            "end",
                            "pageup",
                            "pagedown",
                        ],
                    },
                    "delta_y": {"type": "integer"},
                    "delta_x": {"type": "integer"},
                    "repeat": {"type": "integer"},
                    "selector": {"type": "string"},
                    "selector_type": {
                        "type": "string",
                        "enum": ["css", "xpath", "id", "class_name"],
                    },
                    "behavior": {"type": "string", "enum": ["auto", "smooth"]},
                },
                "required": ["mode"],
            },
        },
        {
            "name": "analyze_codebase",
            "description": "Analyze codebase structure and dependencies using AST analysis.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "directory": {
                        "type": "string",
                        "description": "Directory to analyze (defaults to workspace root)",
                    },
                    "analysis_type": {
                        "type": "string",
                        "enum": ["dependencies", "complexity", "patterns", "all"],
                        "default": "all",
                    },
                    "include_external": {"type": "boolean", "default": False},
                },
            },
        },
        {
            "name": "reindex_workspace",
            "description": "Re-index workspace files into the active MemoryProvider.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "directory": {
                        "type": "string",
                        "description": "Directory to index (defaults to workspace root)",
                    },
                    "force_full": {"type": "boolean", "default": False},
                    "file_types": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        {
            "name": "enhanced_diff",
            "description": "Compare two files with enhanced diff analysis. For Python files, shows semantic changes like added/removed functions and classes.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "file1": {
                        "type": "string",
                        "description": "Path to the first file to compare",
                    },
                    "file2": {
                        "type": "string",
                        "description": "Path to the second file to compare",
                    },
                    "context_lines": {
                        "type": "integer",
                        "description": "Number of context lines to show (default: 3)",
                    },
                    "semantic": {
                        "type": "boolean",
                        "description": "Enable semantic analysis for Python files (default: true)",
                    },
                },
                "required": ["file1", "file2"],
            },
        },
        {
            "name": "analyze_project",
            "description": (
                "Inventory project sources by language. Analyze Python syntax "
                "trees and report skipped directories and parser diagnostics."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "directory": {
                        "type": "string",
                        "description": "Directory to analyze (default: current directory)",
                    },
                    "include_external": {
                        "type": "boolean",
                        "description": (
                            "Include external imports and reference repositories "
                            "unless ignored by Git (default: false)"
                        ),
                    },
                    "format": {
                        "type": "string",
                        "enum": ["text", "json"],
                        "description": "Return text (default) or structured JSON.",
                    },
                    "respect_gitignore": {
                        "type": "boolean",
                        "description": "Use Git to exclude ignored files when available (default: true)",
                    },
                },
            },
        },
        {
            "name": "patch_file",
            "description": "Patch a single file. Prefer the nested JSON operation object; flat legacy fields remain supported temporarily.",
            "aliases": [
                "apply_diff",
                "edit_with_pattern",
                "replace_lines",
                "insert_lines",
                "delete_lines",
            ],
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path to the file to edit",
                    },
                    "operation": {
                        "type": "object",
                        "description": "Canonical nested patch operation object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": [
                                    "unified_diff",
                                    "replace_lines",
                                    "insert_lines",
                                    "delete_lines",
                                    "regex_replace",
                                ],
                            },
                            "diff_content": {"type": "string"},
                            "search_pattern": {"type": "string"},
                            "replacement": {"type": "string"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "after_line": {"type": "integer"},
                            "new_content": {"type": "string"},
                            "verify": {"type": "boolean"},
                        },
                        "required": ["type"],
                    },
                    "operation_type": {
                        "type": "string",
                        "description": "Legacy flat alias for operation.type during migration",
                    },
                    "diff_content": {
                        "type": "string",
                        "description": "Legacy flat alias for unified diffs during migration",
                    },
                    "search_pattern": {
                        "type": "string",
                        "description": "Legacy flat alias for regex replacements during migration",
                    },
                    "replacement": {
                        "type": "string",
                        "description": "Legacy flat alias for regex replacements during migration",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "Legacy flat alias for line-based operations during migration",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Legacy flat alias for line-based operations during migration",
                    },
                    "after_line": {
                        "type": "integer",
                        "description": "Legacy flat alias for insert_lines during migration",
                    },
                    "new_content": {
                        "type": "string",
                        "description": "Legacy flat alias for line-based operations during migration",
                    },
                    "verify": {
                        "type": "boolean",
                        "description": "Legacy flat alias for replace_lines verification during migration",
                    },
                    "backup": {
                        "type": "boolean",
                        "description": "Create backup of original file (default: true)",
                    },
                    "file_path": {
                        "type": "string",
                        "description": "Legacy alias for `path` during migration",
                    },
                },
                "required": ["path", "operation"],
            },
        },
        # Repository management tools
        {
            "name": "create_improvement_pr",
            "description": "Create a draft pull request for improvements to a GitHub repository. Use this when you make enhancements, optimizations, or general improvements to a codebase.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "repo_owner": {
                        "type": "string",
                        "description": "GitHub repository owner",
                    },
                    "repo_name": {
                        "type": "string",
                        "description": "GitHub repository name",
                    },
                    "title": {
                        "type": "string",
                        "description": "Title of the improvement PR",
                    },
                    "description": {
                        "type": "string",
                        "description": "Detailed description of the improvements made",
                    },
                    "files_changed": {
                        "type": "string",
                        "description": "Comma-separated list of files that were changed",
                    },
                },
                "required": ["repo_owner", "repo_name", "title", "description", "files_changed"],
            },
        },
        {
            "name": "create_feature_pr",
            "description": "Create a draft pull request for a new feature in a GitHub repository. Use this when adding new functionality or capabilities to a codebase.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "repo_owner": {
                        "type": "string",
                        "description": "GitHub repository owner",
                    },
                    "repo_name": {
                        "type": "string",
                        "description": "GitHub repository name",
                    },
                    "feature_name": {
                        "type": "string",
                        "description": "Name of the new feature",
                    },
                    "description": {
                        "type": "string",
                        "description": "Description of what the feature does",
                    },
                    "implementation_notes": {
                        "type": "string",
                        "description": "Additional implementation details (optional)",
                    },
                    "files_modified": {
                        "type": "string",
                        "description": "Comma-separated list of files that were modified",
                    },
                },
                "required": [
                    "repo_owner",
                    "repo_name",
                    "feature_name",
                    "description",
                    "files_modified",
                ],
            },
        },
        {
            "name": "create_bugfix_pr",
            "description": "Create a draft pull request for a bug fix in a GitHub repository. Use this when fixing bugs, errors, or issues in a codebase.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "repo_owner": {
                        "type": "string",
                        "description": "GitHub repository owner",
                    },
                    "repo_name": {
                        "type": "string",
                        "description": "GitHub repository name",
                    },
                    "bug_description": {
                        "type": "string",
                        "description": "Description of the bug that was fixed",
                    },
                    "fix_description": {
                        "type": "string",
                        "description": "Description of how the bug was fixed",
                    },
                    "files_fixed": {
                        "type": "string",
                        "description": "Comma-separated list of files that were fixed",
                    },
                },
                "required": [
                    "repo_owner",
                    "repo_name",
                    "bug_description",
                    "fix_description",
                    "files_fixed",
                ],
            },
        },
        {
            "name": "get_repository_status",
            "description": "Get the current status of a GitHub repository including branch, changed files, and GitHub configuration.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "repo_owner": {
                        "type": "string",
                        "description": "GitHub repository owner",
                    },
                    "repo_name": {
                        "type": "string",
                        "description": "GitHub repository name",
                    },
                },
                "required": ["repo_owner", "repo_name"],
            },
        },
        {
            "name": "commit_and_push_changes",
            "description": "Commit and push all specified changes to a local feature branch. Hosted runs must use a draft PR tool.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "repo_owner": {
                        "type": "string",
                        "description": "GitHub repository owner",
                    },
                    "repo_name": {
                        "type": "string",
                        "description": "GitHub repository name",
                    },
                    "commit_message": {
                        "type": "string",
                        "description": "Commit message describing the changes",
                    },
                    "files_to_add": {
                        "type": "string",
                        "description": "Comma-separated list of all changed files to add",
                    },
                },
                "required": ["repo_owner", "repo_name", "commit_message", "files_to_add"],
            },
        },
        {
            "name": "create_and_switch_branch",
            "description": "Create a local feature branch. Draft PR tools prepare separate branches automatically.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "repo_owner": {
                        "type": "string",
                        "description": "GitHub repository owner",
                    },
                    "repo_name": {
                        "type": "string",
                        "description": "GitHub repository name",
                    },
                    "branch_name": {
                        "type": "string",
                        "description": "Name of the new branch to create",
                    },
                },
                "required": ["repo_owner", "repo_name", "branch_name"],
            },
        },
        # ================================================================
        # Sub-Agent / Multi-Agent Tools
        # ================================================================
        {
            "name": "send_message",
            "description": "Send a message to another agent or broadcast to a channel. Use for inter-agent coordination.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "The message content to send",
                    },
                    "target": {
                        "type": "string",
                        "description": "Single recipient agent ID (e.g., 'planner', 'implementer'). Omit to reach human operator.",
                    },
                    "targets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Multiple recipient agent IDs for broadcasting",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Logical channel/room identifier (e.g., 'dev-room')",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["message", "steer", "follow_up"],
                        "description": "Queue for the next model step (message), steer an active task, or request a new FIFO turn (follow_up).",
                    },
                    "delivery_id": {
                        "type": "string",
                        "description": "Retry the same managed message with this idempotency key.",
                    },
                    "target_task_id": {
                        "type": "string",
                        "description": "Optional exact active attempt for steer.",
                    },
                    "expires_in": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "description": "Expire an unconsumed managed message after this many seconds.",
                    },
                    "message_type": {
                        "type": "string",
                        "enum": ["message", "status", "action", "event"],
                        "description": "Type of message (default: 'message')",
                    },
                    "metadata": {
                        "type": "object",
                        "description": "Arbitrary key/value metadata to attach",
                    },
                },
                "required": ["content"],
            },
        },
        {
            "name": "spawn_sub_agent",
            "description": "Create a new sub-agent with isolated or shared session/context. The sub-agent can be used for parallel tasks.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Unique identifier for the sub-agent (required)",
                    },
                    "display_name": {
                        "type": "string",
                        "description": "Optional label, which may be shared by siblings.",
                    },
                    "request_id": {
                        "type": "string",
                        "description": "Replay key scoped to this parent execution.",
                    },
                    "execution_timeout": {
                        "type": "number",
                        "description": "Optional positive execution deadline in seconds after admission. Omit for no deadline.",
                    },
                    "isolation": {
                        "type": "string",
                        "enum": ["inherit", "worktree"],
                        "description": "Use worktree for a separate detached checkout of committed HEAD. A worktree parent always gives each child its own checkout. Requires an isolated session and context window.",
                    },
                    "parent": {
                        "type": "string",
                        "description": "Parent agent ID (default: current agent)",
                    },
                    "persona": {
                        "type": "string",
                        "description": "Persona configuration name to apply",
                    },
                    "system_prompt": {
                        "type": "string",
                        "description": "Custom system prompt for the sub-agent",
                    },
                    "share_session": {
                        "type": "boolean",
                        "description": "Share parent's session (default: false)",
                    },
                    "share_context_window": {
                        "type": "boolean",
                        "description": "Share parent's context window (default: false)",
                    },
                    "context_policy": {
                        "type": "string",
                        "enum": ["task", "inherit"],
                        "description": "Use task for system instructions and the assignment only, or inherit to include parent context.",
                    },
                    "shared_context_window_max_tokens": {
                        "type": "integer",
                        "description": "Token limit when using isolated context window",
                    },
                    "model_config_id": {
                        "type": "string",
                        "description": "Model configuration override",
                    },
                    "model_overrides": {
                        "type": "object",
                        "description": "Model parameters such as temperature, reasoning, and output limits. Select endpoints through a configured model.",
                    },
                    "model_output_max_tokens": {
                        "type": "integer",
                        "description": "Max output tokens for the sub-agent",
                    },
                    "default_tools": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Restrict the child's tools by name. Parent and persona limits still apply. An empty list disables all tools.",
                    },
                    "initial_prompt": {
                        "type": "string",
                        "description": "Initial message to send to the sub-agent after spawn",
                    },
                    "background": {
                        "type": "boolean",
                        "description": "Run agent in background (default: false). When true with initial_prompt, agent executes concurrently.",
                    },
                },
                "required": ["id"],
            },
        },
        *(
            {
                "name": name,
                "description": description,
                "input_schema": {
                    "type": "object",
                    "properties": {
                        selector: {"type": "string", "minLength": 1},
                        "runtime_id": {
                            "type": "string",
                            "description": "Optional guard against a reused agent ID.",
                        },
                    },
                    "required": [selector],
                    "additionalProperties": False,
                },
            }
            for name, (selector, description) in AGENT_CONTROL_TOOLS.items()
        ),
        {
            "name": "get_agent_status",
            "description": "Get status of background agents. Query a specific agent or get all agent statuses.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Specific agent ID to query (optional, returns all if omitted)",
                    },
                    "task_id": {
                        "type": "string",
                        "description": "Select one immutable attempt instead of the latest turn for an agent.",
                    },
                    "result_offset": {
                        "type": "integer",
                        "description": "Read the next page of a selected attempt's response when include_result is true.",
                    },
                    "include_result": {
                        "type": "boolean",
                        "description": "Include result content in response (default: false)",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "wait_for_agents",
            "description": "Wait for one or more background agents to complete.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of agent IDs to wait for (waits for all if omitted)",
                    },
                    "task_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Wait for these exact attempts. Omit ids when supplying task_ids.",
                    },
                    "timeout": {
                        "type": "number",
                        "description": "Timeout in seconds (optional)",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "get_context_info",
            "description": "Get context window sharing information for agents.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "Agent ID to query (default: current agent)",
                    },
                    "include_stats": {
                        "type": "boolean",
                        "description": "Include token usage stats (default: false)",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "sync_context",
            "description": "Synchronize context from parent to child agent (for agents with isolated context windows).",
            "input_schema": {
                "type": "object",
                "properties": {
                    "parent": {
                        "type": "string",
                        "description": "Parent agent ID (source)",
                    },
                    "child": {
                        "type": "string",
                        "description": "Child agent ID (destination)",
                    },
                    "replace": {
                        "type": "boolean",
                        "description": "Replace existing context (default: false, appends)",
                    },
                },
                "required": ["parent", "child"],
            },
        },
        {
            "name": "delegate",
            "description": "Send a task to a specific sub-agent with delegation tracking.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "child": {
                        "type": "string",
                        "description": "Target sub-agent ID",
                    },
                    "content": {
                        "type": "string",
                        "description": "Task content to delegate",
                    },
                    "delivery_id": {
                        "type": "string",
                        "description": "Retry a managed delegation idempotently.",
                    },
                    "parent": {
                        "type": "string",
                        "description": "Parent agent ID (default: current agent)",
                    },
                    "channel": {
                        "type": "string",
                        "description": "Logical channel for the delegation",
                    },
                    "metadata": {
                        "type": "object",
                        "description": "Additional metadata (e.g., priority, deadline)",
                    },
                    "background": {
                        "type": "boolean",
                        "description": "Run delegated task in background (default: false)",
                    },
                    "wait": {
                        "type": "boolean",
                        "description": "Wait for result when background=true (default: false)",
                    },
                    "timeout": {
                        "type": "number",
                        "description": "Timeout in seconds when wait=true",
                    },
                },
                "required": ["child", "content"],
            },
        },
        {
            "name": "delegate_explore_task",
            "description": "Spawn a lightweight sub-agent to autonomously explore a codebase. Returns a summary.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "What to explore/analyze (e.g., 'Summarize the architecture')",
                    },
                    "directory": {
                        "type": "string",
                        "description": "Starting directory (default: current)",
                    },
                    "max_iterations": {
                        "type": "integer",
                        "description": "Optional explicit tool-round limit",
                    },
                },
                "required": ["task"],
            },
        },
    ]

    edit_tool_names = set(get_edit_tool_public_names()) | {
        "patch_file",
        "patch_files",
    }
    schemas = [
        schema for schema in schemas if schema.get("name") not in edit_tool_names
    ]

    insert_after = next(
        (
            index
            for index, schema in enumerate(schemas)
            if schema.get("name") == "create_file"
        ),
        -1,
    )
    edit_schemas = get_edit_tool_schemas()
    if insert_after >= 0:
        schemas[insert_after + 1 : insert_after + 1] = edit_schemas
    else:
        schemas.extend(edit_schemas)

    return schemas
