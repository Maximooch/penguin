"""Tool profile filtering and progressive ``tool_search`` discovery.

Supports a lean ``core`` tool profile (``PENGUIN_TOOL_PROFILE=core``) inspired
by Codex / Pi / Claude Code Tool Search: exposes ~12 razor-sharp coding tools
upfront (cutting static schema prefill from ~8.4k tokens down to ~1.5k tokens)
while allowing models to discover and activate specialized, browser, memory,
subagent, or MCP tools on demand via ``tool_search``.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable, Literal

__all__ = [
    "ToolProfile",
    "CORE_TOOL_PROFILE_NAMES",
    "active_tool_profile",
    "search_tool_catalog",
]

ToolProfile = Literal["full", "core"]

CORE_TOOL_PROFILE_NAMES: tuple[str, ...] = (
    "read_file",
    "read_ref",
    "write_file",
    "edit_file",
    "apply_patch",
    "list_files",
    "find_file",
    "grep_search",
    "execute_command",
    "process_poll",
    "process_stop",
    "tool_search",
    "finish_response",
    "finish_task",
)


def active_tool_profile() -> ToolProfile:
    """Return active tool surface profile from ``PENGUIN_TOOL_PROFILE``."""
    raw = os.getenv("PENGUIN_TOOL_PROFILE", "full").strip().lower()
    if raw in {"core", "lean", "slim", "minimal"}:
        return "core"
    return "full"


def search_tool_catalog(
    tools: Iterable[dict[str, Any]],
    query: str,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Rank registered tool schemas matching ``query`` by name/description/params."""
    q = str(query or "").strip().lower()
    terms = [tok for tok in re.split(r"[\s,/_-]+", q) if tok]
    scored: list[tuple[int, dict[str, Any]]] = []

    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        desc = str(tool.get("description") or "")
        schema = tool.get("input_schema") or tool.get("parameters") or {}
        props = schema.get("properties") if isinstance(schema, dict) else {}
        prop_names = list(props.keys()) if isinstance(props, dict) else []

        if not terms:
            score = 1
        else:
            name_l = name.lower()
            desc_l = desc.lower()
            props_l = " ".join(str(p).lower() for p in prop_names)
            score = 0
            for term in terms:
                if term == name_l:
                    score += 10
                elif term in name_l:
                    score += 5
                if term in desc_l:
                    score += 2
                if term in props_l:
                    score += 1
        if score > 0:
            scored.append(
                (
                    score,
                    {
                        "name": name,
                        "description": desc[:240],
                        "parameters": prop_names,
                    },
                )
            )

    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    max_items = max(1, min(int(limit or 8), 25))
    return [entry for _, entry in scored[:max_items]]
