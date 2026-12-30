"""Message/Part event model for OpenCode TUI compatibility.

This module provides dataclasses and adapters to convert Penguin's internal
streaming events to OpenCode-compatible message/part events for the TUI.
"""

import json
import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Literal, Optional, Tuple

from penguin.system.runtime_events import wrap_opencode_event
from penguin.tui_adapter.action_tag_filter import ActionTagFilter


class PartType(Enum):
    """OpenCode-compatible part types."""

    TEXT = "text"
    REASONING = "reasoning"
    TOOL = "tool"
    STEP_START = "step-start"
    STEP_FINISH = "step-finish"
    PATCH = "patch"


@dataclass
class Part:
    """A part of a message (text, reasoning, tool, etc.)."""

    id: str
    message_id: str
    session_id: str
    type: PartType
    content: Dict[str, Any] = field(default_factory=dict)
    delta: Optional[str] = None  # For streaming text updates


@dataclass
class Message:
    """A message containing multiple parts."""

    id: str
    session_id: str
    role: Literal["user", "assistant", "system"]
    time_created: float
    time_completed: Optional[float] = None
    finish: Optional[str] = None
    model_id: Optional[str] = None
    provider_id: Optional[str] = None
    variant: Optional[str] = None
    agent_id: str = "default"
    parent_id: str = "root"
    path: Dict[str, str] = field(default_factory=dict)
    mode: str = "chat"
    cost: float = 0.0
    error: Optional[Dict[str, Any]] = None
    tokens: Dict[str, Any] = field(
        default_factory=lambda: {
            "input": 0,
            "output": 0,
            "reasoning": 0,
            "cache": {"read": 0, "write": 0},
        }
    )


@dataclass
class EventEnvelope:
    """OpenCode-compatible event wrapper."""

    type: str
    properties: Dict[str, Any]

    def to_sse(self) -> str:
        """Convert to Server-Sent Event format."""
        payload = {"type": self.type, "properties": self.properties}
        return f"data: {json.dumps(payload)}\n\n"


class PartEventAdapter:
    """Adapts Penguin StreamEvent to OpenCode-compatible Part events."""

    def __init__(
        self,
        event_bus: Any,
        persist_callback: Optional[
            Callable[[str, Dict[str, Any]], Optional[Awaitable[None]]]
        ] = None,
        emit_session_status_events: bool = True,
    ):
        self.event_bus = event_bus
        self.persist_callback = persist_callback
        self._emit_session_status_events = bool(emit_session_status_events)
        self._active_messages: Dict[str, Message] = {}
        self._active_parts: Dict[str, Part] = {}
        self._session_id: Optional[str] = None
        self._current_message_id: Optional[str] = None
        self._current_reasoning_part_id: Optional[str] = None
        self._current_text_part_id: Optional[str] = None
        self._last_user_message_id: Optional[str] = None
        self._stream_active: bool = False
        self._stream_has_tools = False
        self._messages_with_content_parts: set[str] = set()
        self._session_status: str = "idle"
        self._default_directory: Optional[str] = None
        self._last_id_ts = 0
        self._last_id_inc = 0
        try:
            from penguin.utils.parser import ActionType

            action_tags = [action_type.value.lower() for action_type in ActionType]
        except Exception:
            action_tags = []
        # One filter per channel, so a tag opened in reasoning cannot hide the
        # answer, or the other way round.
        self._tag_filters = {
            "assistant": ActionTagFilter(action_tags),
            "reasoning": ActionTagFilter(action_tags),
        }
        self._filter_re = re.compile(r"</?finish_response\b[^>]*>?", re.IGNORECASE)

    def set_session(self, session_id: str):
        """Set current session ID for all subsequent events."""
        if self._session_id != session_id:
            self._last_user_message_id = None
        self._session_id = session_id

    def set_directory(self, directory: Optional[str]) -> None:
        """Set default directory for path metadata when context is absent."""
        if isinstance(directory, str) and directory.strip():
            self._default_directory = directory.strip()
            return
        self._default_directory = None

    def _path(self) -> Dict[str, str]:
        try:
            from penguin.system.execution_context import get_current_execution_context

            context = get_current_execution_context()
            if context and context.directory:
                return {"cwd": context.directory, "root": context.directory}
        except Exception:
            pass
        cwd = self._default_directory or os.getenv("PENGUIN_CWD") or os.getcwd()
        return {"cwd": cwd, "root": cwd}

    def _assistant_parent_id(self) -> str:
        return self._last_user_message_id or "root"

    def _mode(self) -> str:
        """Resolve OpenCode message mode from execution context."""
        try:
            from penguin.system.execution_context import get_current_execution_context

            context = get_current_execution_context()
            raw_mode = getattr(context, "agent_mode", None) if context else None
            if isinstance(raw_mode, str):
                normalized = raw_mode.strip().lower()
                if normalized in {"plan", "build"}:
                    return normalized
        except Exception:
            pass
        return "chat"

    def _next_id(self, prefix: str) -> str:
        ts = int(time.time() * 1000)
        if ts == self._last_id_ts:
            self._last_id_inc += 1
        if ts != self._last_id_ts:
            self._last_id_ts = ts
            self._last_id_inc = 0
        stamp = str(ts).rjust(13, "0")
        session_fragment = (
            re.sub(r"[^a-zA-Z0-9]+", "_", self._session_id or "unknown").strip("_")
            or "unknown"
        )
        return f"{prefix}_{session_fragment}_{stamp}_{self._last_id_inc:02d}"

    def _reset_tag_filters(self) -> None:
        for tag_filter in self._tag_filters.values():
            tag_filter.reset()

    def _strip_internal(
        self, text: str, trim: bool = True, channel: str = "assistant"
    ) -> str:
        cleaned = self._tag_filters[channel].feed(text)
        cleaned = self._filter_re.sub("", cleaned)
        return cleaned.strip() if trim else cleaned

    async def _emit_session_status(self, status_type: str):
        await self._emit(
            "session.status",
            {
                "sessionID": self._session_id or "unknown",
                "status": {"type": status_type},
            },
        )

    def _has_tools(self, message_id: str | None = None) -> bool:
        """Derive pending work directly from the owned part records."""
        return any(
            part.type == PartType.TOOL
            and (message_id is None or part.message_id == message_id)
            for part in self._active_parts.values()
        )

    def _stream_owner(self) -> str | None:
        part = self._active_parts.get(self._current_text_part_id or "")
        return part.message_id if part is not None else None

    async def _sync_session_status(self) -> None:
        """Emit session status only when state changes."""
        next_status = (
            "busy" if self._stream_active or self._has_tools() else "idle"
        )
        if next_status == self._session_status:
            return
        self._session_status = next_status
        if not self._emit_session_status_events:
            return
        await self._emit_session_status(next_status)

    async def _ensure_tool_message(
        self,
        message_id: Optional[str] = None,
        agent_id: str = "default",
        model_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        variant: Optional[str] = None,
    ) -> str:
        """Ensure a target assistant message exists for tool parts."""
        existing_message_id = message_id or self._current_message_id
        if existing_message_id and existing_message_id in self._active_messages:
            existing_message = self._active_messages.get(existing_message_id)
            metadata_updated = False
            if isinstance(existing_message, Message):
                if model_id and not existing_message.model_id:
                    existing_message.model_id = model_id
                    metadata_updated = True
                if provider_id and not existing_message.provider_id:
                    existing_message.provider_id = provider_id
                    metadata_updated = True
                if variant and not existing_message.variant:
                    existing_message.variant = variant
                    metadata_updated = True
            self._current_message_id = existing_message_id
            if metadata_updated and isinstance(existing_message, Message):
                await self._emit(
                    "message.updated", self._message_to_dict(existing_message)
                )
            return existing_message_id

        created_message_id = existing_message_id or self._next_id("msg")
        message = Message(
            id=created_message_id,
            session_id=self._session_id or "unknown",
            role="assistant",
            time_created=time.time(),
            model_id=model_id,
            provider_id=provider_id,
            variant=variant,
            agent_id=agent_id,
            parent_id=self._assistant_parent_id(),
            path=self._path(),
            mode=self._mode(),
        )
        self._active_messages[created_message_id] = message
        self._current_message_id = created_message_id
        await self._emit("message.updated", self._message_to_dict(message))
        return created_message_id

    def _message_has_content_parts(self, message_id: str) -> bool:
        """Return whether a message already has text or reasoning parts."""
        if not message_id:
            return False
        if message_id in self._messages_with_content_parts:
            return True
        for part in self._active_parts.values():
            if part.message_id != message_id:
                continue
            if part.type in {PartType.TEXT, PartType.REASONING}:
                return True
        return False

    async def on_stream_start(
        self,
        agent_id: str = "default",
        model_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        variant: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Called when streaming starts - creates Message and initial TextPart.

        Returns:
            Tuple of (message_id, part_id)
        """
        await self._finish_active_stream(commit=False)
        self._reset_tag_filters()

        message: Optional[Message] = None
        reuse_message_id = self._current_message_id
        if reuse_message_id and not self._stream_active:
            candidate = self._active_messages.get(reuse_message_id)
            if (
                isinstance(candidate, Message)
                and candidate.role == "assistant"
                and not self._message_has_content_parts(reuse_message_id)
            ):
                message = candidate

        message_id = (
            message.id if isinstance(message, Message) else self._next_id("msg")
        )
        reasoning_id = self._next_id("part")
        part_id = self._next_id("part")

        # An existing tool-only message may already contain durable results.
        self._stream_has_tools = message is not None
        if message is None:
            message = Message(
                id=message_id,
                session_id=self._session_id or "unknown",
                role="assistant",
                time_created=time.time(),
                model_id=model_id,
                provider_id=provider_id,
                variant=variant,
                agent_id=agent_id,
                parent_id=self._assistant_parent_id(),
                path=self._path(),
                mode=self._mode(),
            )
        else:
            message.time_completed = None
            message.finish = None
            message.error = None
            message.agent_id = agent_id or message.agent_id
            if model_id:
                message.model_id = model_id
            if provider_id:
                message.provider_id = provider_id
            if variant:
                message.variant = variant
        self._active_messages[message_id] = message
        self._current_message_id = message_id
        self._current_text_part_id = part_id
        self._current_reasoning_part_id = reasoning_id

        reasoning_part = Part(
            id=reasoning_id,
            message_id=message_id,
            session_id=self._session_id or "unknown",
            type=PartType.REASONING,
            content={"text": ""},
        )
        self._active_parts[reasoning_id] = reasoning_part

        text_part = Part(
            id=part_id,
            message_id=message_id,
            session_id=self._session_id or "unknown",
            type=PartType.TEXT,
            content={"text": ""},
        )
        self._active_parts[part_id] = text_part

        self._stream_active = True
        self._messages_with_content_parts.add(message_id)
        await self._sync_session_status()
        # The live TUI needs IDs immediately. Only an accepted stream end
        # commits text and reasoning to the transcript.
        await self._emit(
            "message.updated", self._message_to_dict(message), persist=False
        )
        await self._emit(
            "message.part.updated", {"part": self._part_to_dict(reasoning_part)},
            persist=False,
        )
        return message_id, part_id

    async def on_stream_chunk(
        self, message_id: str, part_id: str, chunk: str, message_type: str = "assistant"
    ):
        """Called for each chunk - emits message.part.updated with delta."""
        if (
            not self._stream_active
            or self._current_text_part_id != part_id
            or self._stream_owner() != message_id
        ):
            return
        current_id = (
            self._current_text_part_id
            if message_type != "reasoning"
            else self._current_reasoning_part_id
        )
        part = self._active_parts.get(current_id or part_id)
        if not part:
            return

        chunk = self._strip_internal(
            chunk,
            trim=False,
            channel="reasoning" if message_type == "reasoning" else "assistant",
        )
        # Handle reasoning content separately
        if message_type == "reasoning":
            if not self._current_reasoning_part_id:
                part_id = self._next_id("part")
                part = Part(
                    id=part_id,
                    message_id=message_id,
                    session_id=self._session_id or "unknown",
                    type=PartType.REASONING,
                    content={"text": ""},
                )
                self._active_parts[part_id] = part
                self._current_reasoning_part_id = part_id
                await self._emit(
                    "message.part.updated", {"part": self._part_to_dict(part)},
                    persist=False,
                )
            part = self._active_parts.get(self._current_reasoning_part_id)
            if not part:
                return

        part.content["text"] = f"{part.content.get('text', '')}{chunk}"
        part.delta = chunk

        # Emit with delta for streaming
        await self._emit(
            "message.part.updated",
            {"part": self._part_to_dict(part), "delta": chunk, "transient": True},
            persist=False,
        )

        part.delta = None  # Reset after emit

    async def on_stream_end(self, message_id: str, part_id: str) -> None:
        """Only the matching stream can end its own generation."""
        if part_id != self._current_text_part_id or self._stream_owner() != message_id:
            return
        await self._finish_active_stream()

    async def on_stream_abort(self, message_id: str, part_id: str) -> None:
        """Withdraw uncommitted text without interrupting independent tools."""
        if part_id != self._current_text_part_id or self._stream_owner() != message_id:
            return
        await self._finish_active_stream(commit=False)

    async def _finish_active_stream(
        self, *, sync_status: bool = True, commit: bool = True
    ) -> None:
        """Detach active state before delivery so late callbacks cannot reuse it."""
        if not self._stream_active:
            return
        message_id = self._stream_owner()
        snapshots = []
        trailing_deltas = []
        removals = []
        keep_message = commit or self._stream_has_tools
        for channel, part_id in (
            ("reasoning", self._current_reasoning_part_id),
            ("assistant", self._current_text_part_id),
        ):
            held = self._filter_re.sub("", self._tag_filters[channel].flush())
            part = self._active_parts.pop(part_id, None) if part_id else None
            if part is None:
                continue
            if not commit:
                removals.append({
                    "sessionID": part.session_id,
                    "messageID": part.message_id,
                    "partID": part.id,
                })
                continue
            if held:
                part.content["text"] = f"{part.content.get('text', '')}{held}"
                # Delta-only clients need the buffered tail too. Keep delivery
                # outside the state transition and persist just the snapshot.
                trailing_deltas.append(
                    {"part": self._part_to_dict(part), "delta": held, "transient": True}
                )
            if part.content.get("text"):
                snapshots.append({"part": self._part_to_dict(part)})
        self._stream_active = False
        self._stream_has_tools = False
        self._current_reasoning_part_id = None
        self._current_text_part_id = None
        self._reset_tag_filters()
        message = self._active_messages.get(message_id) if message_id else None
        if not commit and message_id:
            self._messages_with_content_parts.discard(message_id)
            if not keep_message:
                self._active_messages.pop(message_id, None)
                if self._current_message_id == message_id:
                    self._current_message_id = None
            elif message:
                message.finish = "tool-calls"
        completed = None
        if message and not self._has_tools(message_id):
            message.time_completed = time.time()
            completed = self._message_to_dict(message)
        try:
            for properties in removals:
                await self._emit("message.part.removed", properties, persist=False)
            for properties in trailing_deltas:
                await self._emit("message.part.updated", properties, persist=False)
            for properties in snapshots:
                await self._emit("message.part.updated", properties)
            if completed:
                await self._emit("message.updated", completed, persist=keep_message)
            if not keep_message and message_id:
                await self._emit(
                    "message.removed",
                    {"sessionID": self._session_id or "unknown", "messageID": message_id},
                    persist=False,
                )
        finally:
            if sync_status:
                await self._sync_session_status()

    async def on_assistant_error(
        self,
        message: str,
        *,
        error: Optional[Dict[str, Any]] = None,
        agent_id: str = "default",
        model_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        variant: Optional[str] = None,
    ) -> str:
        """Emit a completed assistant message carrying an OpenCode API error."""
        error_data: Dict[str, Any] = {
            "message": message,
            "isRetryable": bool((error or {}).get("retryable", False)),
        }
        status_code = (error or {}).get("status_code")
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            error_data["statusCode"] = status_code

        metadata = {
            key: str(value)
            for key, value in {
                "category": (error or {}).get("category"),
                "diagnostic_id": (error or {}).get("diagnostic_id"),
                "provider": (error or {}).get("provider"),
                "model": (error or {}).get("model"),
            }.items()
            if isinstance(value, str) and value
        }
        if metadata:
            error_data["metadata"] = metadata

        message_id = self._next_id("msg")
        assistant_message = Message(
            id=message_id,
            session_id=self._session_id or "unknown",
            role="assistant",
            time_created=time.time(),
            time_completed=time.time(),
            model_id=model_id,
            provider_id=provider_id,
            variant=variant,
            agent_id=agent_id,
            parent_id=self._assistant_parent_id(),
            path=self._path(),
            mode=self._mode(),
            error={"name": "APIError", "data": error_data},
        )
        self._active_messages[message_id] = assistant_message
        try:
            await self._finish_active_stream(sync_status=False, commit=False)
            await self._emit("message.updated", self._message_to_dict(assistant_message))
        finally:
            await self._sync_session_status()
        return message_id

    async def on_tool_start(
        self,
        tool_name: str,
        tool_input: Dict[str, Any],
        tool_call_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        message_id: Optional[str] = None,
        agent_id: str = "default",
        model_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        variant: Optional[str] = None,
    ) -> str:
        """Called when a tool starts executing.

        Returns:
            part_id for tracking this tool execution
        """
        msg_id = await self._ensure_tool_message(
            message_id=message_id,
            agent_id=agent_id,
            model_id=model_id,
            provider_id=provider_id,
            variant=variant,
        )
        self._current_message_id = msg_id
        target_message_id = msg_id or "unknown"
        if self._stream_owner() == target_message_id:
            self._stream_has_tools = True
        message = self._active_messages.get(target_message_id)
        if message:
            message_updated = False
            if message.finish != "tool-calls":
                message.finish = "tool-calls"
                message_updated = True
            if message.time_completed is not None:
                message.time_completed = None
                message_updated = True
            if message_updated:
                await self._emit("message.updated", self._message_to_dict(message))

        part_id = self._next_id("part")
        call_id = tool_call_id or self._next_id("call")

        start_time = int(time.time() * 1000)
        state: Dict[str, Any] = {
            "status": "running",
            "input": tool_input or {},
            "time": {"start": start_time},
        }
        if metadata:
            state["metadata"] = metadata

        tool_part = Part(
            id=part_id,
            message_id=target_message_id,
            session_id=self._session_id or "unknown",
            type=PartType.TOOL,
            content={
                "callID": call_id,
                "tool": tool_name,
                "state": state,
            },
        )
        self._active_parts[part_id] = tool_part
        await self._sync_session_status()

        await self._emit(
            "message.part.updated", {"part": self._part_to_dict(tool_part)}
        )
        return part_id

    async def on_tool_end(
        self,
        part_id: str,
        output: Any,
        error: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """Called when a tool finishes executing."""
        part = self._active_parts.get(part_id)
        if not part or part.type != PartType.TOOL:
            return

        now = int(time.time() * 1000)
        existing_state = part.content.get("state")
        input_data: Dict[str, Any] = {}
        start_time = now
        existing_meta: Dict[str, Any] = {}
        if isinstance(existing_state, dict):
            existing_input = existing_state.get("input")
            if isinstance(existing_input, dict):
                input_data = existing_input
            time_data = existing_state.get("time")
            if isinstance(time_data, dict) and isinstance(time_data.get("start"), int):
                start_time = time_data["start"]
            meta_data = existing_state.get("metadata")
            if isinstance(meta_data, dict):
                existing_meta = meta_data

        merged_meta = dict(existing_meta)
        if metadata:
            merged_meta.update(metadata)

        new_state: Dict[str, Any] = {
            "status": "error" if error else "completed",
            "input": input_data,
            "time": {"start": start_time, "end": now},
        }
        if error:
            new_state["error"] = error
        else:
            new_state["output"] = output
        if merged_meta:
            new_state["metadata"] = merged_meta

        part.content["state"] = new_state

        message_id = part.message_id
        self._active_parts.pop(part_id, None)
        try:
            await self._emit("message.part.updated", {"part": self._part_to_dict(part)})
            if not self._has_tools(message_id) and self._stream_owner() != message_id:
                message = self._active_messages.get(message_id)
                if message and message.time_completed is None:
                    message.time_completed = time.time()
                    await self._emit("message.updated", self._message_to_dict(message))
        finally:
            await self._sync_session_status()

    async def abort(self, reason: str = "Tool execution was interrupted") -> bool:
        """Abort active stream/tool parts and force session idle state."""
        changed = self._stream_active
        await self._finish_active_stream(commit=False)
        for tool_part_id, part in list(self._active_parts.items()):
            if part.type != PartType.TOOL:
                continue
            await self.on_tool_end(
                tool_part_id,
                "",
                error=reason,
                metadata={"aborted": True},
            )
            changed = True

        self._reset_tag_filters()
        await self._sync_session_status()
        return changed

    async def on_user_message(self, content: str) -> str:
        """Called when user sends a message."""
        return await self.on_user_message_with_metadata(content)

    async def on_user_message_with_metadata(
        self,
        content: str,
        *,
        message_id: Optional[str] = None,
        part_id: Optional[str] = None,
        agent_id: str = "default",
        model_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        variant: Optional[str] = None,
        persist: bool = True,
    ) -> str:
        """Called when user sends a message with optional OpenCode metadata."""
        await self._finish_active_stream(commit=False)
        # A new user turn should not let future tool-only assistant work attach
        # to the previously completed assistant message.
        self._current_message_id = None
        self._current_text_part_id = None
        self._current_reasoning_part_id = None
        self._reset_tag_filters()

        resolved_message_id = message_id or self._next_id("msg")

        message = Message(
            id=resolved_message_id,
            session_id=self._session_id or "unknown",
            role="user",
            time_created=time.time(),
            time_completed=None,
            model_id=model_id,
            provider_id=provider_id,
            variant=variant,
            agent_id=agent_id,
            parent_id="root",
            path=self._path(),
            mode=self._mode(),
        )
        self._last_user_message_id = resolved_message_id

        # Create text part for user message
        resolved_part_id = part_id or self._next_id("part")
        text_part = Part(
            id=resolved_part_id,
            message_id=resolved_message_id,
            session_id=self._session_id or "unknown",
            type=PartType.TEXT,
            content={"text": content},
        )

        await self._emit(
            "message.updated",
            self._message_to_dict(message),
            persist=persist,
        )
        await self._emit(
            "message.part.updated",
            {"part": self._part_to_dict(text_part)},
            persist=persist,
        )
        message.time_completed = time.time()
        await self._emit(
            "message.updated",
            self._message_to_dict(message),
            persist=persist,
        )

        return resolved_message_id

    async def update_assistant_usage(
        self,
        message_id: str,
        *,
        tokens: Optional[Dict[str, Any]] = None,
        cost: Optional[float] = None,
        accumulate: bool = False,
    ) -> None:
        """Update assistant message usage/cost metadata and re-emit message.updated."""
        message = self._active_messages.get(message_id)
        if message is None:
            message = Message(
                id=message_id,
                session_id=self._session_id or "unknown",
                role="assistant",
                time_created=time.time(),
                time_completed=time.time(),
                agent_id="default",
                parent_id=self._assistant_parent_id(),
                path=self._path(),
                mode=self._mode(),
            )
            self._active_messages[message_id] = message

        if message.role != "assistant":
            return

        if isinstance(tokens, dict):
            raw_cache = tokens.get("cache")
            cache: Dict[str, Any] = raw_cache if isinstance(raw_cache, dict) else {}
            prev_tokens = message.tokens if (accumulate and isinstance(message.tokens, dict)) else {}
            prev_cache = prev_tokens.get("cache") if isinstance(prev_tokens.get("cache"), dict) else {}
            message.tokens = {
                "input": max(int(prev_tokens.get("input", 0) or 0), 0) + max(int(tokens.get("input", 0) or 0), 0),
                "output": max(int(prev_tokens.get("output", 0) or 0), 0) + max(int(tokens.get("output", 0) or 0), 0),
                "reasoning": max(int(prev_tokens.get("reasoning", 0) or 0), 0) + max(int(tokens.get("reasoning", 0) or 0), 0),
                "cache": {
                    "read": max(int(prev_cache.get("read", 0) or 0), 0) + max(int(cache.get("read", 0) or 0), 0),
                    "write": max(int(prev_cache.get("write", 0) or 0), 0) + max(int(cache.get("write", 0) or 0), 0),
                },
            }

        if isinstance(cost, (int, float)):
            prev_cost = max(float(message.cost or 0.0), 0.0) if accumulate else 0.0
            message.cost = prev_cost + max(float(cost), 0.0)

        await self._emit("message.updated", self._message_to_dict(message))

    def _message_to_dict(self, msg: Message) -> Dict[str, Any]:
        """Convert Message to OpenCode-compatible dict."""
        base = {
            "id": msg.id,
            "sessionID": msg.session_id,
            "role": msg.role,
            "time": {
                "created": int(msg.time_created * 1000),
                "completed": int(msg.time_completed * 1000)
                if msg.time_completed
                else None,
            },
        }
        if msg.role == "assistant":
            result = {
                **base,
                "parentID": msg.parent_id,
                "modelID": msg.model_id,
                "providerID": msg.provider_id,
                "variant": msg.variant,
                "mode": msg.mode,
                "agent": msg.agent_id,
                "path": msg.path or self._path(),
                "cost": msg.cost,
                "tokens": msg.tokens,
            }
            if msg.finish:
                result["finish"] = msg.finish
            if msg.error:
                result["error"] = msg.error
            return result
        if msg.role == "user":
            return {
                **base,
                "agent": msg.agent_id,
                "model": {
                    "providerID": msg.provider_id or "penguin",
                    "modelID": msg.model_id or "penguin-default",
                },
            }
        return base

    def _part_to_dict(self, part: Part) -> Dict[str, Any]:
        """Convert Part to OpenCode-compatible dict."""
        result = {
            "id": part.id,
            "messageID": part.message_id,
            "sessionID": part.session_id,
            "type": part.type.value,
        }
        # Merge content fields
        result.update(part.content)
        return result

    async def _emit(
        self,
        event_type: str,
        properties: Dict[str, Any],
        *,
        persist: bool = True,
    ):
        """Emit through EventBus with OpenCode envelope format."""
        if persist and self.persist_callback is not None:
            try:
                result = self.persist_callback(event_type, properties)
                if result is not None:
                    await result
            except Exception:
                pass
        await self.event_bus.emit(
            "opencode_event",
            wrap_opencode_event(event_type, properties),
        )


__all__ = ["EventEnvelope", "Message", "Part", "PartEventAdapter", "PartType"]
