"""Prepare a single tool call under the caller's execution context."""

from __future__ import annotations

import copy
import json
from typing import TYPE_CHECKING, Any

from penguin.memory.access import memory_tool_allowed
from penguin.multi.policy import (
    SUBAGENT_TOOL_NAMES,
    disabled_subagent_result,
    subagents_enabled,
)
from penguin.security.session_access import ToolScopeMismatch
from penguin.security.tool_approval import (
    PreparedToolCall,
    filesystem_targets,
    normalize_process_launch,
)
from penguin.tools.core.archive_access import archive_tool_allowed
from penguin.tools.providers.client import active_client_tools
from penguin.tools.providers.mcp import MCPToolProvider

if TYPE_CHECKING:
    from penguin.tools.tool_manager import ToolManager

__all__ = ["prepare_tool_call"]


def prepare_tool_call(
    manager: ToolManager,
    requested_name: str,
    tool_input: dict[str, Any] | str,
    context: dict[str, Any] | None,
) -> PreparedToolCall | str:
    """Capture arguments, authority, provider and file targets before approval.

    Both sync and async entry points reject invalid inputs here, before a
    permission request can be created or any handler can start.
    """
    disabled = manager._isolated_tool_error(requested_name)
    if disabled is not None:
        return disabled
    name = manager._canonical_tool_name(requested_name)
    if not manager.tool_capability_policy.allows(requested_name, name):
        return manager.tool_capability_policy.denial_json(requested_name)
    try:
        ctx = manager._merged_execution_context(context)
    except ToolScopeMismatch as exc:
        return json.dumps(
            {"error": "permission_denied", "tool": name, "reason": str(exc)}
        )
    agent = ctx.get("agent_id") or "default"
    ctx["agent_policy_revision"] = manager.agent_policies.revision(agent)
    if manager._permission_enabled and manager.agent_policies.get(agent) is None:
        return json.dumps(
            {
                "error": "permission_denied",
                "tool": name,
                "reason": f"Agent '{agent}' has no registered policy",
            }
        )
    policy = manager.effective_tool_policy(ctx)
    if not policy.allows(requested_name, name):
        return policy.denial_json(requested_name)
    if not archive_tool_allowed(manager, name, ctx):
        return json.dumps(
            {
                "error": "permission_denied",
                "tool": name,
                "reason": "Saved conversations are unavailable in this scope.",
            }
        )
    if not memory_tool_allowed(manager, name, ctx):
        return json.dumps(
            {
                "error": "permission_denied",
                "tool": name,
                "reason": "Memory tools are disabled in this scope.",
            }
        )
    if name == "spawn_sub_agent" and isinstance(tool_input, dict):
        # The model may select conversation topology but cannot invent a more
        # privileged parent when spawning from a restricted child.
        if agent != "default":
            tool_input = {**tool_input, "parent": agent}
    if name in SUBAGENT_TOOL_NAMES and not subagents_enabled(ctx):
        return json.dumps(disabled_subagent_result(name))
    if "approval_policy" in ctx:
        ctx["approval_policy"] = copy.deepcopy(ctx["approval_policy"])
    try:
        root = manager._bind_file_roots(ctx, name)
    except (ValueError, OSError, RuntimeError) as exc:
        return json.dumps(
            {"error": "permission_denied", "tool": name, "reason": str(exc)}
        )
    if name == "ordered_tool_batch":
        try:
            tool_input = manager._normalize_ordered_batch_input(tool_input)
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)})

    arguments = tool_input if isinstance(tool_input, dict) else {}
    if name in {"reindex_workspace", "analyze_codebase"} and not arguments.get(
        "directory"
    ):
        directory = manager.workspace_root if name == "reindex_workspace" else root
        arguments = {**arguments, "directory": directory}
    provider = manager._get_mcp_provider()
    mcp = provider if provider.is_mcp_tool(name) else None
    ctx.pop("_mcp_resource", None)
    ctx.pop("mcp", None)
    mcp_approval = None
    try:
        if mcp is not None:
            if isinstance(mcp, MCPToolProvider):
                mcp_approval = mcp.approval_for(name)
            if mcp_approval is None:
                return json.dumps({
                    "error": "permission_denied", "tool": name,
                    "reason": "MCP tool unavailable. Refresh the server catalog first.",
                })
            # Paths in an MCP payload belong to the server's own input schema.
            arguments = copy.deepcopy(arguments)
            ctx["mcp"] = mcp_approval.labels()
            ctx["_mcp_resource"] = mcp_approval.resource(arguments)
        else:
            arguments = manager._normalize_tool_input_paths(arguments, root)
            if name in {"execute_command", "process_start"}:
                arguments = normalize_process_launch(arguments, root)
            if name in {"conversation_search", "conversation_open"}:
                ctx, arguments = manager._archive_permission_input(ctx, arguments)
            if name in {"add_summary_note", "add_declarative_note"}:
                arguments = {
                    **arguments,
                    "_note_workspace": str(manager.workspace_root),
                }
        paths = filesystem_targets(name, arguments, ctx)
    except (ValueError, TypeError, OSError, RuntimeError):
        return json.dumps(
            {
                "error": "permission_denied",
                "tool": name,
                "reason": "Cannot resolve tool targets safely.",
            }
        )
    client = active_client_tools(manager) if mcp is None else None
    return PreparedToolCall(
        requested_name=requested_name,
        name=name,
        arguments=arguments,
        context=ctx,
        paths=paths,
        client=client if client is not None and client.handles(name) else None,
        mcp=mcp,
        mcp_approval=mcp_approval,
    )
