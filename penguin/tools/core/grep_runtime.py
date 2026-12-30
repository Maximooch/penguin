"""Bind grep results to the caller's active source tree and visible dialogue."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.tools.core.grep_search import search_owner, search_scope
from penguin.tools.core.source_files import read_filter

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.tools.tool_manager import ToolManager

__all__ = ["run_grep"]


def _conversation_text(core: Any, owner: tuple[str, str]) -> Iterator[str]:
    """Inspect a matching active view only, without loading a saved session."""
    from penguin.system.conversation import is_human_visible_message
    from penguin.system.state import MessageCategory

    session_id, agent_id = owner
    if not session_id:
        return
    get_view = getattr(getattr(core, "engine", None), "get_conversation_manager", None)
    if callable(get_view):
        view = get_view(agent_id)
        conversation = getattr(view, "conversation", None)
    else:
        manager = getattr(core, "conversation_manager", None)
        conversation = getattr(manager, "agent_sessions", {}).get(agent_id)
        if conversation is None and agent_id == "default":
            conversation = getattr(manager, "conversation", None)
    session = getattr(conversation, "session", None)
    if session is None or session.id != session_id:
        return
    session_agent = (session.metadata or {}).get("agent_id")
    if session_agent and session_agent != agent_id:
        return
    for message in reversed(tuple(session.messages)):
        if (
            message.role not in {"user", "assistant"}
            or message.category != MessageCategory.DIALOG
            or message.message_type != "message"
            or (message.agent_id and message.agent_id != agent_id)
            or (agent_id != "default" and not session_agent and not message.agent_id)
            or not is_human_visible_message(message)
        ):
            continue
        if isinstance(message.content, str):
            yield message.content
        elif isinstance(message.content, list):
            for part in message.content:
                if (
                    isinstance(part, dict)
                    and part.get("type") in {"text", "input_text", "output_text"}
                    and isinstance(part.get("text"), str)
                ):
                    yield part["text"]


def _format(result: dict[str, Any]) -> dict[str, Any]:
    """Retain the text-block interface and identify each match's source."""
    file = result["type"] == "file"
    if file:
        label = f"File: {result['path']}\nLine: {result['line']}\nContent"
    else:
        label = "Message content"
    block: dict[str, Any] = {
        "type": "text",
        "source": "files" if file else "conversation",
        "match": result["match"],
        "text": f"{label}: {result['content']}\nMatch: {result['match']}",
    }
    if file:
        block.update(path=result["path"], line=result["line"])
    return block


def run_grep(
    manager: ToolManager,
    query: str,
    *,
    context: dict[str, Any],
    scope: str | None,
    search_files: bool | None,
    k: int,
    case_sensitive: bool,
) -> list[dict[str, Any]]:
    """Inspect the same directory checked at dispatch, with agent path filters."""
    selected = search_scope(scope, search_files)
    owner = search_owner(context)
    root = Path(context["directory"])
    core = getattr(manager, "_core", None)
    matches = manager.grep_search.search(
        query,
        k=k,
        case_sensitive=case_sensitive,
        scope=selected,
        root_dir=root,
        workspace=Path(manager.workspace_root),
        allowed=read_filter(manager, context, "grep_search"),
        owner=owner,
        messages=_conversation_text(core, owner) if core is not None else None,
    )
    return [_format(result) for result in matches]
