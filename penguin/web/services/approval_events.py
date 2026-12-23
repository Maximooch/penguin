"""Approval WebSocket manager and OpenCode permission payload formatters.

Extracted from ``penguin/web/routes.py`` to keep the HTTP routing layer thin.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastapi import WebSocket

__all__ = [
    "ApprovalWebSocketManager",
    "approval_request_to_permission_payload",
    "approval_request_to_permission_reply_payload",
    "permission_name_for_request",
]

logger = logging.getLogger(__name__)


class ApprovalWebSocketManager:
    """Manages WebSocket connections for approval notifications.

    Tracks active WebSocket connections and provides methods to
    broadcast approval events to connected clients.

    Note: The asyncio.Lock is lazily initialized on first async access
    to avoid creating it before the event loop is running.
    """

    def __init__(self):
        # Map of session_id -> list of WebSocket connections
        self._connections: Dict[str, List[WebSocket]] = {}
        # All connections (for broadcast)
        self._all_connections: List[WebSocket] = []
        # Lazy-initialized lock (created on first async access)
        self._lock: Optional[asyncio.Lock] = None

    def _get_lock(self) -> asyncio.Lock:
        """Get or create the asyncio lock (must be called within event loop)."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def connect(self, websocket: WebSocket, session_id: Optional[str] = None):
        """Register a WebSocket connection."""
        async with self._get_lock():
            self._all_connections.append(websocket)
            if session_id:
                if session_id not in self._connections:
                    self._connections[session_id] = []
                self._connections[session_id].append(websocket)
        logger.debug(
            f"WebSocket connected: session={session_id}, total={len(self._all_connections)}"
        )

    async def disconnect(self, websocket: WebSocket, session_id: Optional[str] = None):
        """Unregister a WebSocket connection."""
        async with self._get_lock():
            if websocket in self._all_connections:
                self._all_connections.remove(websocket)
            if session_id and session_id in self._connections:
                if websocket in self._connections[session_id]:
                    self._connections[session_id].remove(websocket)
                if not self._connections[session_id]:
                    del self._connections[session_id]
        logger.debug(
            f"WebSocket disconnected: session={session_id}, total={len(self._all_connections)}"
        )

    async def update_session(
        self, websocket: WebSocket, old_session_id: Optional[str], new_session_id: str
    ):
        """Atomically update a WebSocket's session mapping without disconnecting.

        This prevents missed events during session transitions by keeping
        the connection in _all_connections throughout the operation.
        """
        async with self._get_lock():
            # Remove from old session mapping (but NOT from _all_connections)
            if old_session_id and old_session_id in self._connections:
                if websocket in self._connections[old_session_id]:
                    self._connections[old_session_id].remove(websocket)
                if not self._connections[old_session_id]:
                    del self._connections[old_session_id]

            # Add to new session mapping
            if new_session_id not in self._connections:
                self._connections[new_session_id] = []
            if websocket not in self._connections[new_session_id]:
                self._connections[new_session_id].append(websocket)

        logger.debug(f"WebSocket session updated: {old_session_id} -> {new_session_id}")

    async def send_to_session(self, session_id: str, event: str, data: dict):
        """Send an event to all connections for a session."""
        async with self._get_lock():
            # Copy list to prevent race condition during iteration
            connections = list(self._connections.get(session_id, []))

        for ws in connections:
            try:
                await ws.send_json({"event": event, "data": data})
            except Exception as e:
                logger.warning(f"Failed to send to session {session_id}: {e}")

    async def broadcast(self, event: str, data: dict):
        """Broadcast an event to all connected clients."""
        async with self._get_lock():
            connections = list(self._all_connections)

        for ws in connections:
            try:
                await ws.send_json({"event": event, "data": data})
            except Exception as e:
                logger.warning(f"Failed to broadcast: {e}")

    async def send_approval_required(self, request_dict: dict):
        """Send an approval_required event."""
        session_id = request_dict.get("session_id")
        if session_id:
            await self.send_to_session(session_id, "approval_required", request_dict)
        # Also broadcast to all (for monitoring/admin UIs)
        await self.broadcast("approval_required", request_dict)

    async def send_approval_resolved(self, request_dict: dict):
        """Send an approval_resolved event."""
        session_id = request_dict.get("session_id")
        if session_id:
            await self.send_to_session(session_id, "approval_resolved", request_dict)
        await self.broadcast("approval_resolved", request_dict)


def _schedule_opencode_event(event_type: str, properties: dict[str, Any]) -> None:
    schedule_opencode_event(
        lambda: getattr(router, "core", None),
        event_type,
        properties,
        logger=logger,
    )


def _permission_name_for_request(request_dict: dict[str, Any]) -> str:
    tool_name = request_dict.get("tool_name")
    if isinstance(tool_name, str):
        mapping = {
            "read_file": "read",
            "enhanced_read": "read",
            "list_files": "list",
            "get_file_map": "list",
            "find_file": "glob",
            "grep_search": "grep",
            "edit_file": "edit",
            "apply_patch": "edit",
            "create_folder": "edit",
            "create_file": "edit",
            "write_file": "edit",
            "write_to_file": "edit",
            "enhanced_write": "edit",
            "patch_file": "edit",
            "patch_files": "edit",
            "apply_diff": "edit",
            "edit_with_pattern": "edit",
            "replace_lines": "edit",
            "insert_lines": "edit",
            "delete_lines": "edit",
            "multiedit_apply": "edit",
            "execute_command": "bash",
            "code_execution": "bash",
            "webfetch": "webfetch",
            "delegate_explore_task": "task",
            "delegate": "task",
            "spawn_sub_agent": "task",
        }
        mapped = mapping.get(tool_name.strip())
        if mapped:
            return mapped

    operation = request_dict.get("operation")
    if isinstance(operation, str):
        op = operation.strip().lower()
        if op.startswith("filesystem.read"):
            return "read"
        if op.startswith("filesystem.list"):
            return "list"
        if op.startswith("filesystem"):
            return "edit"
        if op.startswith("process"):
            return "bash"
        if op.startswith("network.fetch"):
            return "webfetch"
    return "tool"


def _approval_request_to_permission_payload(
    request_dict: dict[str, Any],
) -> dict[str, Any]:
    context = request_dict.get("context")
    context_data = context if isinstance(context, dict) else {}
    resource = request_dict.get("resource")
    resources = context_data.get("resources")
    patterns = (
        resources
        if isinstance(resources, list) and resources
        else [resource] if isinstance(resource, str) and resource.strip() else ["*"]
    )

    metadata: dict[str, Any] = {
        "reason": request_dict.get("reason"),
        "operation": request_dict.get("operation"),
        "tool_name": request_dict.get("tool_name"),
        "resource": request_dict.get("resource"),
        "can_enable_full_access": context_data.get("can_enable_full_access", False),
    }
    wave_deferred = context_data.get("wave_deferred_calls")
    if isinstance(wave_deferred, list) and wave_deferred:
        metadata["wave_deferred_calls"] = [str(item) for item in wave_deferred]
    tool_input = context_data.get("tool_input")
    if isinstance(tool_input, dict):
        metadata.update(tool_input)

    payload: dict[str, Any] = {
        "id": request_dict.get("id"),
        "sessionID": request_dict.get("session_id") or "",
        "permission": _permission_name_for_request(request_dict),
        "patterns": patterns,
        "always": patterns,
        "metadata": metadata,
    }

    if _permission_name_for_request(request_dict) == "edit":
        metadata.setdefault("filepath", patterns[0])

    tool_payload = context_data.get("tool")
    if isinstance(tool_payload, dict):
        message_id = tool_payload.get("messageID")
        call_id = tool_payload.get("callID")
        if isinstance(message_id, str) and isinstance(call_id, str):
            payload["tool"] = {
                "messageID": message_id,
                "callID": call_id,
            }

    return payload


def _approval_request_to_permission_reply_payload(
    request_dict: dict[str, Any],
) -> dict[str, Any]:
    status = request_dict.get("status")
    resolution_scope = request_dict.get("resolution_scope")
    if status == "approved":
        reply = "always" if resolution_scope in {"session", "pattern"} else "once"
    else:
        reply = "reject"
    return {
        "sessionID": request_dict.get("session_id") or "",
        "requestID": request_dict.get("id"),
        "reply": reply,
    }



permission_name_for_request = _permission_name_for_request
approval_request_to_permission_payload = _approval_request_to_permission_payload
approval_request_to_permission_reply_payload = (
    _approval_request_to_permission_reply_payload
)
