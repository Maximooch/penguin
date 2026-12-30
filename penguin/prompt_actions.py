"""Compatibility exports for on-demand help and the runtime tool protocol.

Rendering a system prompt imports only penguin.prompt.protocol. The editing
registry and detailed examples are loaded when an integration requests this
reference module.
"""

from penguin.prompt.protocol import (
    COMPLETION_TOOLS,
    TOOL_INVOCATION_PROTOCOL,
    get_runtime_tool_protocol,
)
from penguin.prompt.tool_guides import get_tool_guide, render_group

__all__ = [
    "AGENT_TOOLS",
    "BROWSER_TOOLS",
    "COMPLETION_TOOLS",
    "EXECUTION_TOOLS",
    "FILE_EDITING_TOOLS",
    "FILE_OPERATION_TOOLS",
    "MCP_TOOL_GUIDANCE",
    "MEMORY_TOOLS",
    "QUESTION_TOOLS",
    "SEARCH_TOOLS",
    "SKILL_TOOLS",
    "TODO_TOOLS",
    "TOOL_INVOCATION_PROTOCOL",
    "get_runtime_tool_protocol",
    "get_tool_guide",
]

AGENT_TOOLS = render_group("Multi-Agent & Messaging")
BROWSER_TOOLS = render_group("Browser Automation")
EXECUTION_TOOLS = render_group("Execution")
FILE_EDITING_TOOLS = render_group("File Editing")
FILE_OPERATION_TOOLS = render_group("File Operations")
MCP_TOOL_GUIDANCE = render_group("MCP-Hosted Tools")
MEMORY_TOOLS = render_group("Memory & Notes")
QUESTION_TOOLS = render_group("Interactive Questions")
SEARCH_TOOLS = render_group("Search")
SKILL_TOOLS = render_group("Skills")
TODO_TOOLS = render_group("Todo Tracking")
