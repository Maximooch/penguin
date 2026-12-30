"""Bounded, content-free activity stream and read-only dashboard projections."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from penguin.core_runtime.session_lookup import (
    find_session_store,
    load_without_switching,
)
from penguin.gateway.channels import GatewayError
from penguin.system.conversation import is_human_visible_message
from penguin.system.execution_context import get_current_execution_context
from penguin.utils.events import EventBus

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["Activity", "overview", "transcript"]

_UI_EVENTS = (
    "action",
    "action_result",
    "tool",
    "tool_call",
    "tool_result",
    "error",
    "warning",
    "token_update",
    "agent.lifecycle",
    "message",
)
Event = dict[str, Any]


class Activity:
    """Fan out selected MessageBus and UI metadata without slowing producers."""

    def __init__(self, core: Any) -> None:
        self.ui = core.event_bus
        self.bus = EventBus.get_instance()
        self.recent: deque[Event] = deque(maxlen=100)
        self.last: dict[str, str] = {}
        self._clients: set[asyncio.Queue[Event]] = set()
        self._sequence = 0

    def start(self) -> None:
        """Attach listeners once during the application lifespan."""
        for name in _UI_EVENTS:
            self.ui.subscribe(name, self.record)
        self.bus.subscribe("bus.message", self._message)

    def stop(self) -> None:
        """Remove listeners before shutting down the Engine."""
        self.bus.unsubscribe("bus.message", self._message)
        for name in _UI_EVENTS:
            self.ui.unsubscribe(name, self.record)

    @contextmanager
    def subscribe(self) -> Iterator[asyncio.Queue[Event]]:
        """Return a per-connection queue and remove it on disconnect."""
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=100)
        self._clients.add(queue)
        try:
            yield queue
        finally:
            self._clients.discard(queue)

    async def _message(self, data: dict[str, Any]) -> None:
        """Reduce a MessageBus envelope to a safe activity row."""
        kind = str(data.get("message_type") or "message")
        metadata = data.get("metadata") or {}
        await self.record(
            kind if kind.startswith("gateway.") else "bus.message",
            {
                "agent_id": data.get("recipient")
                if kind == "gateway.request"
                else data.get("sender"),
                "session_id": data.get("session_id"),
                "channel": data.get("channel"),
                "job_id": metadata.get("job_id")
                if kind.startswith("gateway.")
                else None,
                "run_id": metadata.get("run_id"),
            },
        )

    async def record(self, event: str, data: dict[str, Any]) -> None:
        """Keep counts and names only. Omit arguments, outputs, prompts and errors."""
        if not isinstance(data, dict):
            return
        context = get_current_execution_context()
        agent = (
            data.get("agent_id") or (context.agent_id if context else None) or "default"
        )
        session = data.get("session_id") or (context.session_id if context else None)
        timestamp = datetime.now(timezone.utc).isoformat()
        self._sequence += 1
        item: Event = {
            "id": self._sequence,
            "time": timestamp,
            "event": event,
            "agent_id": str(agent)[:96],
            "session_id": str(session or "")[:160],
        }
        channel = data.get("channel")
        if isinstance(channel, str):
            item["channel"] = channel[:32]
        if event.startswith("gateway.") and isinstance(data.get("job_id"), str):
            item["job_id"] = data["job_id"][:96]
            run_id = data.get("run_id")
            if isinstance(run_id, str) and re.fullmatch("[0-9a-f]{32}", run_id):
                item["run_id"] = run_id
        if event.startswith(("action", "tool")):
            name = (
                data.get("tool_name")
                or data.get("name")
                or data.get("action_name")
                or data.get("action")
            )
            if isinstance(name, str):
                item["tool"] = name[:100]
        if event == "token_update":
            usage = data.get("usage") or data.get("current_context") or data
            if isinstance(usage, dict):
                for key in (
                    "total_tokens",
                    "current_tokens",
                    "input_tokens",
                    "output_tokens",
                ):
                    if isinstance(usage.get(key), int):
                        item[key] = usage[key]
                # ConversationManager reports context size separately from
                # provider input/output counts.
                current = usage.get(
                    "current_total_tokens", data.get("current_total_tokens")
                )
                if isinstance(current, int):
                    item["current_tokens"] = current
        self.last[item["agent_id"]] = timestamp
        self.recent.append(item)
        for queue in self._clients:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(item)


def overview(
    core: Any, active: dict[str, str], last: dict[str, str], busy: set[str]
) -> dict[str, Any]:
    """Project agent, session and task state without switching the active session."""
    busy = busy | active.keys()
    rows = core.conversation_manager.list_all_conversations(limit_per_agent=100)
    sessions = []
    seen = set()
    running = set(active.values())
    for row in sorted(rows, key=lambda row: row.get("last_active") or "", reverse=True):
        sid = row["id"]
        if sid in seen:
            continue
        seen.add(sid)
        agent = row.get("agent_id") or "default"
        if sid in busy:
            running.add(agent)
        sessions.append(
            {
                "id": sid,
                "title": row.get("title") or sid,
                "agent_id": agent,
                "last_active": row.get("last_active"),
                "messages": row.get("message_count", 0),
                "active": sid in busy,
            }
        )
    for sid in busy - seen:
        agent = active.get(sid, "default")
        running.add(agent)
        sessions.insert(
            0,
            {
                "id": sid,
                "title": "Active session",
                "agent_id": agent,
                "last_active": last.get(agent),
                "messages": 0,
                "active": True,
            },
        )
    agents = []
    for agent in core.engine.list_agents() if core.engine else []:
        recent = next(
            (s["last_active"] for s in sessions if s["agent_id"] == agent), None
        )
        agents.append(
            {
                "id": agent,
                "state": "running" if agent in running else "idle",
                "last_active": last.get(agent) or recent,
            }
        )
    projects = {
        project.id: project.name for project in core.project_manager.list_projects()
    }
    tasks = [
        {
            "id": task.id,
            "title": task.title,
            "project_id": task.project_id,
            "project_name": projects.get(task.project_id),
            "status": getattr(task.status, "value", task.status),
            "priority": task.priority,
        }
        for task in core.project_manager.list_tasks()
    ]
    return {"agents": agents, "sessions": sessions, "tasks": tasks}


def transcript(core: Any, session_id: str) -> list[dict[str, str]]:
    """Show human-facing text, excluding system instructions and tool internals."""
    session, _ = find_session_store(
        core, session_id, load_session=load_without_switching
    )
    if session is None or session.id != session_id:
        raise GatewayError("Session not found", code="UNKNOWN_SESSION")
    messages = []
    for message in session.messages:
        if message.role not in {"user", "assistant"} or not is_human_visible_message(
            message
        ):
            continue
        content = message.content
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        if isinstance(content, str) and content.strip():
            messages.append(
                {
                    "role": message.role,
                    "text": content,
                    "time": message.timestamp,
                }
            )
    return messages
