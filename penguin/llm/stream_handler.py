"""Stream handling for LLM responses.

This module provides:
- StreamHandler: Abstract base class for processing raw provider streams
- DefaultStreamHandler: Basic implementation for OpenAI-style streams
- StreamingStateManager: State machine for managing streaming lifecycle

The StreamingStateManager is the main class for managing streaming state,
coalescing chunks, tracking reasoning content, and generating events for UI.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple
import uuid


class StreamState(Enum):
    """States for the streaming state machine."""
    INACTIVE = "inactive"
    ACTIVE = "active"
    FINALIZING = "finalizing"


@dataclass
class StreamEvent:
    """Represents an event to be emitted during streaming."""
    event_type: str  # "stream_chunk", "stream_start", "stream_end"
    data: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {"event_type": self.event_type, "data": self.data}


@dataclass
class StreamingConfig:
    """Configuration for streaming behavior."""
    # Coalescing thresholds
    min_emit_interval: float = 0.04  # ~25 fps
    min_emit_chars: int = 12  # minimum chars before emit

    # Empty response handling
    max_empty_chunks_before_warning: int = 3

    # Placeholder for empty responses (WALLET_GUARD)
    empty_response_placeholder: str = "[Empty response from model]"


@dataclass
class FinalizedMessage:
    """Result of finalizing a streaming message."""
    content: str
    reasoning: str
    role: str
    metadata: Dict[str, Any]
    was_empty: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content": self.content,
            "reasoning": self.reasoning,
            "role": self.role,
            "metadata": self.metadata,
            "was_empty": self.was_empty,
        }


class StreamingStateManager:
    """Manages streaming state, coalescing, and event generation.

    This class is a state machine that handles:
    - State transitions: INACTIVE → ACTIVE → FINALIZING → INACTIVE
    - Content accumulation (assistant and reasoning separately)
    - Chunk coalescing to avoid per-token UI updates
    - Empty response handling (WALLET_GUARD)
    - Event generation for UI updates

    Usage:
        manager = StreamingStateManager()

        # Process chunks
        for chunk in provider_stream:
            events = manager.handle_chunk(chunk, message_type="assistant")
            for event in events:
                await emit_ui_event(event.event_type, event.data)

        # Finalize
        message, events = manager.finalize()
        for event in events:
            await emit_ui_event(event.event_type, event.data)

        # Use the finalized message
        conversation.add_message(message.role, message.content, metadata=message.metadata)
    """

    def __init__(self, config: Optional[StreamingConfig] = None):
        self.config = config or StreamingConfig()
        self._reset_state()

    def _reset_state(self) -> None:
        """Reset all state to initial values."""
        self._state = StreamState.INACTIVE
        self._stream_id: Optional[str] = None
        self._content = ""
        self._reasoning_content = ""
        self._message_type: Optional[str] = None
        self._role = "assistant"
        self._metadata: Dict[str, Any] = {}
        self._started_at: Optional[datetime] = None
        self._last_update: Optional[datetime] = None
        self._empty_response_count = 0
        self._error: Optional[str] = None

    # --- Properties ---

    @property
    def state(self) -> StreamState:
        """Current state of the streaming state machine."""
        return self._state

    @property
    def is_active(self) -> bool:
        """Whether streaming is currently active."""
        return self._state == StreamState.ACTIVE

    @property
    def content(self) -> str:
        """Accumulated assistant content."""
        return self._content

    @property
    def reasoning_content(self) -> str:
        """Accumulated reasoning content."""
        return self._reasoning_content

    @property
    def stream_id(self) -> Optional[str]:
        """Unique ID for the current stream."""
        return self._stream_id

    @property
    def error(self) -> Optional[str]:
        """Error message if any."""
        return self._error

    @property
    def empty_response_count(self) -> int:
        """Number of consecutive empty chunks received."""
        return self._empty_response_count

    # --- Core Methods ---

    def handle_chunk(
        self,
        chunk: str,
        message_type: Optional[str] = None,
        role: str = "assistant",
    ) -> List[StreamEvent]:
        """Process a streaming chunk and return events to emit.

        Args:
            chunk: The content chunk to process
            message_type: Type of message - "assistant", "reasoning", etc.
            role: The role of the message (default: "assistant")

        Returns:
            List of StreamEvent objects to emit
        """
        events: List[StreamEvent] = []
        message_type = message_type or "assistant"
        now = datetime.now()

        # Handle empty/whitespace chunks
        if not chunk:
            events.extend(self._handle_empty_chunk(message_type, role, now))
            return events

        # Reset empty counter on actual content
        self._empty_response_count = 0

        # Activate streaming if not already active
        if self._state == StreamState.INACTIVE:
            self._activate(message_type, role, now)

        # Handle reasoning vs assistant content
        if message_type == "reasoning":
            events.extend(self._handle_reasoning_chunk(chunk, role, now))
        else:
            events.extend(self._handle_assistant_chunk(chunk, message_type, role, now))

        return events

    def finalize(self) -> Tuple[Optional[FinalizedMessage], List[StreamEvent]]:
        """Finalize the current streaming message.

        Returns:
            Tuple of (FinalizedMessage or None, list of events to emit)
        """
        events: List[StreamEvent] = []

        if self._state == StreamState.INACTIVE:
            return None, events

        self._state = StreamState.FINALIZING

        # Handle empty response (WALLET_GUARD)
        content = self._content
        was_empty = False
        if not content.strip():
            content = self.config.empty_response_placeholder
            was_empty = True
            self._metadata["was_empty"] = True

        # Build final metadata
        final_metadata = {
            **self._metadata,
            "has_reasoning": bool(self._reasoning_content),
        }
        if self._reasoning_content:
            final_metadata["reasoning"] = self._reasoning_content
            # Rough token estimate: ~4 chars per token
            final_metadata["reasoning_length"] = len(self._reasoning_content) // 4

        # Remove streaming flag
        final_metadata.pop("is_streaming", None)

        # Create finalized message
        message = FinalizedMessage(
            content=content,
            reasoning=self._reasoning_content,
            role=self._role,
            metadata=final_metadata,
            was_empty=was_empty,
        )

        # Emit final event
        events.append(StreamEvent(
            event_type="stream_chunk",
            data={
                "stream_id": self._stream_id,
                "chunk": "",
                "is_final": True,
                "message_type": "assistant",
                "role": self._role,
                "content": self._content,
                "reasoning": self._reasoning_content,
                "metadata": final_metadata,
            }
        ))

        # Reset state
        self._reset_state()

        return message, events

    def force_activate(self, message_type: str = "assistant", role: str = "assistant") -> None:
        """Force activation of streaming (for edge cases like empty first chunk).

        This is used by WALLET_GUARD to ensure streaming is active even when
        the first chunk is empty/whitespace.
        """
        if self._state == StreamState.INACTIVE:
            self._activate(message_type, role, datetime.now())

    def abort(self) -> List[StreamEvent]:
        """Abort the current stream without finalizing.

        Returns:
            List of events to emit (e.g., abort notification)
        """
        events: List[StreamEvent] = []

        if self._state != StreamState.INACTIVE:
            events.append(StreamEvent(
                event_type="stream_chunk",
                data={
                    "stream_id": self._stream_id,
                    "chunk": "",
                    "is_final": True,
                    "aborted": True,
                    "message_type": self._message_type,
                    "role": self._role,
                    "content": self._content,
                    "reasoning": self._reasoning_content,
                }
            ))

        self._reset_state()
        return events

    # --- Private Methods ---

    def _activate(self, message_type: str, role: str, now: datetime) -> None:
        """Activate streaming state."""
        self._state = StreamState.ACTIVE
        self._stream_id = uuid.uuid4().hex
        self._content = ""
        self._reasoning_content = ""
        self._message_type = message_type
        self._role = role
        self._started_at = now
        self._metadata = {"is_streaming": True}
        self._empty_response_count = 0
        self._error = None

    def _handle_empty_chunk(
        self,
        message_type: str,
        role: str,
        now: datetime,
    ) -> List[StreamEvent]:
        """Handle empty chunk - WALLET_GUARD logic."""
        events: List[StreamEvent] = []

        # WALLET_GUARD: Even empty chunks must activate streaming
        # so finalize() can run and add placeholder
        if self._state == StreamState.INACTIVE:
            self._activate(message_type, role, now)

        self._empty_response_count += 1

        if self._empty_response_count > self.config.max_empty_chunks_before_warning:
            if not self._error:
                self._error = "Multiple empty responses received"

        return events

    def _handle_reasoning_chunk(
        self,
        chunk: str,
        role: str,
        now: datetime,
    ) -> List[StreamEvent]:
        """Handle reasoning content - emit immediately without coalescing."""
        self._reasoning_content += chunk
        self._last_update = now

        return [self._create_chunk_event(
            chunk=chunk,
            message_type="reasoning",
            is_final=False,
            is_reasoning=True,
        )]

    def _handle_assistant_chunk(
        self,
        chunk: str,
        message_type: str,
        role: str,
        now: datetime,
    ) -> List[StreamEvent]:
        """Handle assistant content - emit immediately without coalescing."""
        self._content += chunk
        self._last_update = now

        return [self._create_chunk_event(
            chunk=chunk,
            message_type=message_type,
            is_final=False,
        )]

    def _create_chunk_event(
        self,
        chunk: str,
        message_type: str,
        is_final: bool,
        is_reasoning: bool = False,
    ) -> StreamEvent:
        """Create a stream_chunk event."""
        return StreamEvent(
            event_type="stream_chunk",
            data={
                "stream_id": self._stream_id,
                "chunk": chunk,
                "is_final": is_final,
                "message_type": message_type,
                "role": self._role,
                "content_so_far": self._content,
                "reasoning_so_far": self._reasoning_content,
                "metadata": self._metadata,
                "is_reasoning": is_reasoning,
            }
        )


# --- Multi-Agent Streaming Support ---

class AgentStreamingStateManager:
    """Manages per-agent StreamingStateManager instances.

    This allows multiple agents to stream simultaneously without interference.
    Each agent gets its own StreamingStateManager with isolated state.

    Usage:
        manager = AgentStreamingStateManager()

        # Process chunks for different agents in parallel
        events1 = manager.handle_chunk("Hello ", agent_id="agent1")
        events2 = manager.handle_chunk("World ", agent_id="agent2")

        # Finalize each agent independently
        msg1, events1 = manager.finalize(agent_id="agent1")
        msg2, events2 = manager.finalize(agent_id="agent2")

    Backward Compatibility:
        - Methods without agent_id use the default agent
        - Properties delegate to the default agent's manager
        - Single-agent usage remains unchanged
    """

    DEFAULT_AGENT_ID = "default"

    def __init__(self, config: Optional[StreamingConfig] = None):
        """Initialize with optional shared configuration.

        Args:
            config: StreamingConfig to use for all agent managers.
                    If None, each manager gets default config.
        """
        self._config = config
        self._managers: Dict[str, StreamingStateManager] = {}

    def get_manager(self, agent_id: Optional[str] = None) -> StreamingStateManager:
        """Get or create a StreamingStateManager for the given agent.

        Args:
            agent_id: Agent identifier. Uses DEFAULT_AGENT_ID if None.

        Returns:
            StreamingStateManager for the agent.
        """
        aid = agent_id or self.DEFAULT_AGENT_ID
        if aid not in self._managers:
            self._managers[aid] = StreamingStateManager(self._config)
        return self._managers[aid]

    def handle_chunk(
        self,
        chunk: str,
        agent_id: Optional[str] = None,
        message_type: Optional[str] = None,
        role: str = "assistant",
    ) -> List[StreamEvent]:
        """Process a chunk for a specific agent.

        Args:
            chunk: The content chunk to process
            agent_id: Agent identifier (default: DEFAULT_AGENT_ID)
            message_type: Type of message - "assistant", "reasoning", etc.
            role: The role of the message (default: "assistant")

        Returns:
            List of StreamEvent objects to emit
        """
        manager = self.get_manager(agent_id)
        events = manager.handle_chunk(chunk, message_type=message_type, role=role)

        # Tag events with agent_id for routing
        for event in events:
            event.data["agent_id"] = agent_id or self.DEFAULT_AGENT_ID

        return events

    def finalize(
        self, agent_id: Optional[str] = None
    ) -> Tuple[Optional[FinalizedMessage], List[StreamEvent]]:
        """Finalize streaming for a specific agent.

        Args:
            agent_id: Agent identifier (default: DEFAULT_AGENT_ID)

        Returns:
            Tuple of (FinalizedMessage or None, list of events to emit)
        """
        aid = agent_id or self.DEFAULT_AGENT_ID
        manager = self.get_manager(aid)
        message, events = manager.finalize()

        # Tag events with agent_id
        for event in events:
            event.data["agent_id"] = aid

        return message, events

    def force_activate(
        self,
        agent_id: Optional[str] = None,
        message_type: str = "assistant",
        role: str = "assistant",
    ) -> None:
        """Force activation of streaming for a specific agent.

        Args:
            agent_id: Agent identifier (default: DEFAULT_AGENT_ID)
            message_type: Type of message
            role: Role of the message
        """
        manager = self.get_manager(agent_id)
        manager.force_activate(message_type=message_type, role=role)

    def abort(self, agent_id: Optional[str] = None) -> List[StreamEvent]:
        """Abort streaming for a specific agent.

        Args:
            agent_id: Agent identifier (default: DEFAULT_AGENT_ID)

        Returns:
            List of events to emit
        """
        aid = agent_id or self.DEFAULT_AGENT_ID
        manager = self.get_manager(aid)
        events = manager.abort()

        for event in events:
            event.data["agent_id"] = aid

        return events

    # --- Agent State Queries ---

    def is_agent_active(self, agent_id: str) -> bool:
        """Check if a specific agent is currently streaming.

        Args:
            agent_id: Agent identifier

        Returns:
            True if the agent is actively streaming
        """
        manager = self._managers.get(agent_id)
        return manager.is_active if manager else False

    def get_agent_content(self, agent_id: str) -> str:
        """Get accumulated content for a specific agent.

        Args:
            agent_id: Agent identifier

        Returns:
            Accumulated content string
        """
        manager = self._managers.get(agent_id)
        return manager.content if manager else ""

    def get_agent_reasoning(self, agent_id: str) -> str:
        """Get accumulated reasoning content for a specific agent.

        Args:
            agent_id: Agent identifier

        Returns:
            Accumulated reasoning content string
        """
        manager = self._managers.get(agent_id)
        return manager.reasoning_content if manager else ""

    def get_active_agents(self) -> List[str]:
        """Get list of currently streaming agent IDs.

        Returns:
            List of agent IDs that are actively streaming
        """
        return [aid for aid, mgr in self._managers.items() if mgr.is_active]

    def cleanup_agent(self, agent_id: str) -> None:
        """Remove an agent's streaming state (for agent termination).

        Args:
            agent_id: Agent identifier to remove
        """
        self._managers.pop(agent_id, None)

    # --- Backward Compatibility Properties ---
    # These delegate to the default agent for single-agent usage

    @property
    def is_active(self) -> bool:
        """Whether streaming is active for the default agent."""
        return self.get_manager().is_active

    @property
    def content(self) -> str:
        """Accumulated content for the default agent."""
        return self.get_manager().content

    @property
    def reasoning_content(self) -> str:
        """Accumulated reasoning content for the default agent."""
        return self.get_manager().reasoning_content

    @property
    def stream_id(self) -> Optional[str]:
        """Stream ID for the default agent."""
        return self.get_manager().stream_id

    @property
    def state(self) -> StreamState:
        """State for the default agent."""
        return self.get_manager().state


class MultiStreamMux:
    """Multiplexes concurrent inference streams (elastic cores) for one agent.

    Unlike ``AgentStreamingStateManager`` (one active stream per agent),
    ``MultiStreamMux`` lets a single Penguin agent run multiple interchangeable
    compute cores concurrently, tagging every emitted ``StreamEvent`` with
    ``core_id`` and ``tier`` (``L0``–``L3``) and automatically reaping finished
    lanes when compute scales back down to 1 thread.
    """

    def __init__(
        self,
        agent_id: str = "default",
        config: Optional[StreamingConfig] = None,
    ) -> None:
        self.agent_id = agent_id
        self.config = config or StreamingConfig()
        self._lanes: Dict[str, Tuple[str, str, StreamingStateManager]] = {}
        self._peak_active: int = 0

    def open_lane(
        self,
        core_id: str,
        core_role: str = "primary",
        *,
        tier: str = "L3",
    ) -> StreamingStateManager:
        """Register or return a streaming lane for ``core_id``."""
        if core_id not in self._lanes:
            self._lanes[core_id] = (
                core_role,
                tier,
                StreamingStateManager(self.config),
            )
            self._peak_active = max(self._peak_active, len(self._lanes))
        return self._lanes[core_id][2]

    def handle_chunk(
        self,
        core_id: str,
        chunk: str,
        *,
        core_role: str = "primary",
        tier: str = "L3",
        message_type: Optional[str] = None,
        role: str = "assistant",
    ) -> List[StreamEvent]:
        """Process a chunk for a specific core and tag emitted events."""
        manager = self.open_lane(core_id, core_role=core_role, tier=tier)
        lane_role, lane_tier, _ = self._lanes[core_id]
        events = manager.handle_chunk(chunk, message_type=message_type, role=role)
        for event in events:
            event.data["agent_id"] = self.agent_id
            event.data["core_id"] = core_id
            event.data["core_role"] = lane_role
            event.data["tier"] = lane_tier
        return events

    def finalize_lane(
        self,
        core_id: str,
        *,
        reap: bool = True,
    ) -> Tuple[Optional[FinalizedMessage], List[StreamEvent]]:
        """Finalize a core's stream and optionally remove its lane."""
        entry = self._lanes.get(core_id)
        if entry is None:
            return None, []
        lane_role, lane_tier, manager = entry
        message, events = manager.finalize()
        for event in events:
            event.data["agent_id"] = self.agent_id
            event.data["core_id"] = core_id
            event.data["core_role"] = lane_role
            event.data["tier"] = lane_tier
        if reap:
            self._lanes.pop(core_id, None)
        return message, events

    def active_core_ids(self) -> List[str]:
        """Return the IDs of all currently active streaming lanes."""
        return [
            cid for cid, (_role, _tier, mgr) in self._lanes.items() if mgr.is_active
        ]

    @property
    def active_count(self) -> int:
        """Number of currently open lanes."""
        return len(self._lanes)

    @property
    def peak_active(self) -> int:
        """Highest number of simultaneous open lanes observed."""
        return self._peak_active


# --- Legacy Abstract Classes (kept for backward compatibility) ---

class StreamHandler(ABC):
    """Abstract base class for processing raw provider streams.

    This handles the provider-specific stream format (e.g., OpenAI chunks).
    For state management and event generation, use StreamingStateManager.
    """

    def __init__(self, chunk_callback: Callable[[str], None] = None):
        """
        Initialize with optional callback for chunk processing
        Args:
            chunk_callback: Function to handle each chunk of streamed content
        """
        self.chunk_callback = chunk_callback

    @abstractmethod
    async def handle_stream(self, stream: AsyncIterator[Any]) -> str:
        """Process a stream and return the collected response"""
        pass


class DefaultStreamHandler(StreamHandler):
    """Default implementation for OpenAI-style streaming responses."""

    async def handle_stream(self, stream: AsyncIterator[Any]) -> str:
        collected_chunks = []
        try:
            async for chunk in stream:
                if hasattr(chunk, "choices") and chunk.choices:
                    delta = chunk.choices[0].delta
                    if hasattr(delta, "content") and delta.content:
                        collected_chunks.append(delta.content)
                        if self.chunk_callback:
                            self.chunk_callback(delta.content)
            return "".join(collected_chunks)
        except Exception as e:
            raise ValueError(f"Error processing stream: {str(e)}")


__all__ = [
    "StreamState",
    "StreamEvent",
    "StreamingConfig",
    "FinalizedMessage",
    "StreamingStateManager",
    "AgentStreamingStateManager",
    "MultiStreamMux",
    "StreamHandler",
    "DefaultStreamHandler",
]
