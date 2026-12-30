"""An asynchronous Python client for Penguin.

Use an async context manager to own a core and release its resources.

    async with PenguinClient() as client:
        reply = await client.chat("Summarize this project.")
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

from .core import PenguinCore
from .core_runtime.client_runtime import ClientStream, close_owned_core, response_text
from .prompt.controls import PromptOptions, PromptSettings, PromptUpdate

__all__ = [
    "ChatOptions",
    "CheckpointInfo",
    "ModelInfo",
    "PenguinClient",
    "TaskOptions",
    "create_client",
]

logger = logging.getLogger(__name__)


@dataclass
class ChatOptions:
    """Options for chat interactions."""
    conversation_id: Optional[str] = None
    context: Optional[Dict[str, Any]] = None
    context_files: Optional[List[str]] = None
    streaming: bool = False
    max_iterations: Optional[int] = None
    image_path: Optional[str] = None
    agent_id: Optional[str] = None


def _input_data(message: str, options: ChatOptions) -> dict[str, str]:
    data = {"text": message}
    if options.image_path:
        data["image_path"] = options.image_path
    return data


@dataclass
class TaskOptions:
    """Options for task execution."""
    name: Optional[str] = None
    description: Optional[str] = None
    continuous: bool = False
    time_limit: Optional[int] = None
    context: Optional[Dict[str, Any]] = None
    max_iterations: Optional[int] = None


@dataclass
class CheckpointInfo:
    """Information about a checkpoint."""
    id: str
    name: Optional[str]
    description: Optional[str]
    created_at: str
    type: str
    session_id: str


@dataclass
class ModelInfo:
    """Information about a model."""
    id: str
    name: str
    provider: str
    vision_enabled: bool
    max_output_tokens: Optional[int]
    current: bool

    @property
    def max_tokens(self) -> Optional[int]:
        """Backward-compatible alias for max output tokens."""
        return self.max_output_tokens


class PenguinClient:
    """High-level Python client for Penguin functionality."""

    def __init__(
        self,
        config_path: Optional[str] = None,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        workspace_path: Optional[str] = None
    ):
        """Initialize the Penguin client.
        
        Args:
            config_path: Path to config file (optional)
            model: Model to use (optional, overrides config)
            provider: Provider to use (optional, overrides config)
            workspace_path: Workspace directory (optional)
        """
        self.config_path = config_path
        self.model = model
        self.provider = provider
        self.workspace_path = workspace_path
        self._core: Optional[PenguinCore] = None
        self._initialized = False
        self._lifecycle = asyncio.Lock()
        self._streams: set[ClientStream] = set()

    async def initialize(self) -> None:
        """Initialize one core, even when multiple tasks enter concurrently."""
        async with self._lifecycle:
            if self._initialized:
                return
            try:
                self._core = await PenguinCore.create(
                    model=self.model,
                    provider=self.provider,
                    workspace_path=self.workspace_path,
                    fast_startup=True,
                    show_progress=False,
                )
            except Exception as exc:
                logger.error(
                    "Penguin client initialization failed (%s)", type(exc).__name__
                )
                raise RuntimeError("Penguin client initialization failed") from exc
            self._initialized = True

    @property
    def core(self) -> PenguinCore:
        """Get the core instance, ensuring it's initialized."""
        if not self._initialized or not self._core:
            raise RuntimeError(
                "Client not initialized. Call await client.initialize() first."
            )
        return self._core

    # Chat and Conversation Methods
    # ------------------------------------------------------------------

    async def chat(self, message: str, options: Optional[ChatOptions] = None) -> str:
        """Send a chat message and get response.

        Args:
            message: The message to send
            options: Chat options (conversation_id, context, etc.)

        Returns:
            The assistant's response
        """
        opts = options or ChatOptions()

        if opts.image_path or opts.max_iterations is not None:
            # Image-only chat keeps the message facade's single-turn behavior.
            # An explicit iteration budget opts into the multi-step engine.
            context = dict(opts.context or {})
            if opts.max_iterations is None:
                context["tools_enabled"] = False
            result = await self.core.process(
                input_data=_input_data(message, opts),
                context=context,
                conversation_id=opts.conversation_id,
                agent_id=opts.agent_id,
                context_files=opts.context_files,
                streaming=opts.streaming,
                max_iterations=opts.max_iterations,
                multi_step=opts.max_iterations is not None,
            )
            return response_text(result)

        response = await self.core.process_message(
            message=message,
            context=opts.context,
            conversation_id=opts.conversation_id,
            agent_id=opts.agent_id,
            context_files=opts.context_files,
            streaming=opts.streaming,
        )

        return response

    async def stream_chat(
        self, message: str, options: Optional[ChatOptions] = None
    ) -> AsyncGenerator[str, None]:
        """Yield assistant text, raising PenguinError on a failed terminal result."""
        opts = options or ChatOptions()
        stream = ClientStream(
            self.core,
            input_data=_input_data(message, opts),
            context=opts.context,
            conversation_id=opts.conversation_id,
            agent_id=opts.agent_id,
            max_iterations=opts.max_iterations,
            context_files=opts.context_files,
        )
        self._streams.add(stream)
        try:
            async for token in stream:
                yield token
        finally:
            self._streams.discard(stream)
            await stream.close()

    async def list_conversations(self) -> List[Dict[str, Any]]:
        """List all conversations."""
        return self.core.list_conversations()

    async def get_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        """Get a specific conversation."""
        return self.core.get_conversation(conversation_id)

    async def create_conversation(self) -> str:
        """Create a new conversation."""
        return self.core.create_conversation()

    def get_prompt_options(self) -> PromptOptions:
        """List work modes, overlays, response styles and personality profiles."""
        return self.core.get_prompt_options()

    async def get_prompt_settings(
        self, session_id: str, *, agent_id: str = "default"
    ) -> PromptSettings:
        """Read an existing session's composition, revision and diagnostics."""
        return await self.core.get_prompt_settings(session_id, agent_id=agent_id)

    async def update_prompt_settings(
        self, session_id: str, update: PromptUpdate, *, agent_id: str = "default"
    ) -> PromptSettings:
        """Change selected dimensions only if the supplied revision is current."""
        return await self.core.update_prompt_settings(
            session_id, update, agent_id=agent_id
        )

    # Checkpoint Management Methods
    # ------------------------------------------------------------------

    async def create_checkpoint(
        self,
        name: Optional[str] = None,
        description: Optional[str] = None
    ) -> str:
        """Create a conversation checkpoint.
        
        Args:
            name: Optional checkpoint name
            description: Optional checkpoint description
            
        Returns:
            Checkpoint ID
        """
        return await self.core.create_checkpoint(name=name, description=description)

    async def rollback_to_checkpoint(self, checkpoint_id: str) -> bool:
        """Rollback conversation to a checkpoint.
        
        Args:
            checkpoint_id: The checkpoint ID to rollback to
            
        Returns:
            True if successful, False otherwise
        """
        return await self.core.rollback_to_checkpoint(checkpoint_id)

    async def branch_from_checkpoint(
        self,
        checkpoint_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None
    ) -> str:
        """Create a new conversation branch from a checkpoint.
        
        Args:
            checkpoint_id: The checkpoint to branch from
            name: Optional branch name
            description: Optional branch description
            
        Returns:
            New branch/conversation ID
        """
        return await self.core.branch_from_checkpoint(
            checkpoint_id, name=name, description=description
        )

    async def list_checkpoints(
        self,
        session_id: Optional[str] = None,
        limit: int = 50
    ) -> List[CheckpointInfo]:
        """List available checkpoints.
        
        Args:
            session_id: Optional session filter
            limit: Maximum number of checkpoints to return
            
        Returns:
            List of checkpoint information
        """
        checkpoints = self.core.list_checkpoints(session_id=session_id, limit=limit)

        return [
            CheckpointInfo(
                id=cp["id"],
                name=cp.get("name"),
                description=cp.get("description"),
                created_at=cp["created_at"],
                type=cp["type"],
                session_id=cp["session_id"]
            )
            for cp in checkpoints
        ]

    async def cleanup_checkpoints(self) -> int:
        """Clean up old checkpoints according to retention policy.
        
        Returns:
            Number of checkpoints cleaned up
        """
        return await self.core.cleanup_old_checkpoints()

    # Model Management Methods
    # ------------------------------------------------------------------

    async def list_models(self) -> List[ModelInfo]:
        """List available models.
        
        Returns:
            List of model information
        """
        models = self.core.list_available_models()

        return [
            ModelInfo(
                id=model["id"],
                name=model["name"],
                provider=model["provider"],
                vision_enabled=model.get("vision_enabled", False),
                max_output_tokens=model.get("max_output_tokens", model.get("max_tokens")),
                current=model.get("current", False)
            )
            for model in models
        ]

    async def switch_model(self, model_id: str) -> bool:
        """Switch to a different model.
        
        Args:
            model_id: The model to switch to
            
        Returns:
            True if successful, False otherwise
        """
        return await self.core.load_model(model_id)

    async def get_current_model(self) -> Optional[ModelInfo]:
        """Get current model information.
        
        Returns:
            Current model info, or None if no model loaded
        """
        model_data = self.core.get_current_model()
        if not model_data:
            return None

        return ModelInfo(
            id=model_data["model"],
            name=model_data["model"],
            provider=model_data["provider"],
            vision_enabled=model_data.get("vision_enabled", False),
            max_output_tokens=model_data.get("max_output_tokens", model_data.get("max_tokens")),
            current=True
        )

    # Task Execution Methods
    # ------------------------------------------------------------------

    async def execute_task(
        self,
        prompt: str,
        options: Optional[TaskOptions] = None
    ) -> Dict[str, Any]:
        """Execute a task using the Engine.
        
        Args:
            prompt: The task prompt/description
            options: Task execution options
            
        Returns:
            Task execution results
        """
        opts = options or TaskOptions()

        # Use Engine if available, fallback to process
        if hasattr(self.core, 'engine') and self.core.engine:
            return await self.core.engine.run_task(
                task_prompt=prompt,
                max_iterations=opts.max_iterations,
                task_name=opts.name or "API Task",
                task_context=opts.context or {},
                enable_events=True
            )
        else:
            # Fallback to regular process method
            return await self.core.process(
                input_data={"text": prompt},
                context=opts.context,
                max_iterations=opts.max_iterations,
            )

    async def start_run_mode(
        self,
        options: Optional[TaskOptions] = None,
        event_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None
    ) -> None:
        """Start autonomous run mode.
        
        Args:
            options: Run mode options
            event_callback: Optional callback for run mode events
        """
        opts = options or TaskOptions()

        await self.core.start_run_mode(
            name=opts.name,
            description=opts.description,
            context=opts.context,
            continuous=opts.continuous,
            time_limit=opts.time_limit,
            stream_event_callback=event_callback
        )

    # System and Diagnostics Methods
    # ------------------------------------------------------------------

    async def get_system_info(self) -> Dict[str, Any]:
        """Get comprehensive system information."""
        return self.core.get_system_info()

    async def get_system_status(self) -> Dict[str, Any]:
        """Get current system status."""
        return self.core.get_system_status()

    async def get_token_usage(self) -> Dict[str, Any]:
        """Get token usage statistics."""
        return self.core.get_token_usage()

    async def get_checkpoint_stats(self) -> Dict[str, Any]:
        """Get checkpoint system statistics."""
        return self.core.get_checkpoint_stats()

    # File and Context Methods
    # ------------------------------------------------------------------

    async def load_context_files(self, file_paths: List[str]) -> bool:
        """Load context files into the current conversation.
        
        Args:
            file_paths: List of file paths to load
            
        Returns:
            True if successful
        """
        try:
            load = self.core.conversation_manager.load_context_file
            for file_path in file_paths:
                if not await asyncio.to_thread(load, file_path):
                    return False
            return True
        except Exception as exc:
            logger.error("Context file load failed (%s)", type(exc).__name__)
            return False

    async def list_context_files(self) -> List[Dict[str, Any]]:
        """List available context files."""
        return self.core.list_context_files()

    # Agent management helpers
    # ------------------------------------------------------------------

    def create_agent(
        self,
        agent_id: str,
        *,
        system_prompt: Optional[str] = None,
        activate: bool = False,
        **kwargs,  # Legacy params - persona, model config, etc. stored in metadata
    ) -> None:
        """Register a new agent.

        Note: Legacy parameters (persona, model_config, etc.) are accepted but
        no longer stored in Core state. Agent config should be derived at runtime.
        """
        self.core.ensure_agent_conversation(agent_id, system_prompt=system_prompt)
        if activate:
            self.core.set_active_agent(agent_id)

    def create_sub_agent(
        self,
        agent_id: str,
        *,
        parent_agent_id: str,
        system_prompt: Optional[str] = None,
        share_session: bool = True,
        share_context_window: bool = True,
        shared_context_window_max_tokens: Optional[int] = None,
        activate: bool = False,
        **kwargs,  # Legacy params
    ) -> None:
        """Register a sub-agent bound to a parent agent."""
        if shared_context_window_max_tokens is None:
            shared_context_window_max_tokens = kwargs.pop("shared_cw_max_tokens", None)
        else:
            kwargs.pop("shared_cw_max_tokens", None)

        self.core.create_sub_agent(
            agent_id,
            parent_agent_id=parent_agent_id,
            system_prompt=system_prompt,
            share_session=share_session,
            share_context_window=share_context_window,
            shared_context_window_max_tokens=shared_context_window_max_tokens,
            **kwargs,
        )
        if activate:
            self.core.set_active_agent(agent_id)

    def list_agents(self) -> List[str]:
        """List registered agent identifiers."""
        return self.core.list_agents()

    def list_sub_agents(self, parent_agent_id: Optional[str] = None) -> Dict[str, List[str]]:
        """List sub-agents mapped to their parent agents."""
        return self.core.list_sub_agents(parent_agent_id)

    # Agent roster and profiles
    # ------------------------------------------------------------------

    def get_agent_roster(self) -> List[Dict[str, Any]]:
        """Return detailed roster for all registered agents (JSON friendly)."""
        return self.core.get_agent_roster()

    def get_agent_profile(self, agent_id: str) -> Optional[Dict[str, Any]]:
        """Return roster information for a single agent."""
        return self.core.get_agent_profile(agent_id)

    # Agent pause/resume helpers
    # ------------------------------------------------------------------

    def pause_agent(self, agent_id: str) -> None:
        """Mark an agent as paused (engine-driven actions should be skipped)."""
        self.core.set_agent_paused(agent_id, True)

    def resume_agent(self, agent_id: str) -> None:
        """Mark an agent as resumed."""
        self.core.set_agent_paused(agent_id, False)

    async def unregister_agent(self, agent_id: str, *, preserve_conversation: bool = False) -> bool:
        """Unregister an agent and optionally remove its conversation state."""
        result = self.core.unregister_agent(agent_id, preserve_conversation=preserve_conversation)
        if asyncio.iscoroutine(result):
            result = await result
        return bool(result)

    async def send_to_agent(
        self,
        agent_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: Optional[Dict[str, Any]] = None,
        channel: Optional[str] = None,
    ) -> bool:
        """Forward a structured message to an agent via MessageBus."""
        return await self.core.send_to_agent(
            agent_id,
            content,
            message_type=message_type,
            metadata=metadata,
            channel=channel,
        )

    async def send_to_human(
        self,
        content: Any,
        *,
        message_type: str = "status",
        metadata: Optional[Dict[str, Any]] = None,
        channel: Optional[str] = None,
    ) -> bool:
        """Forward a structured message to the human recipient via MessageBus."""
        return await self.core.send_to_human(
            content,
            message_type=message_type,
            metadata=metadata,
            channel=channel,
        )

    # What if there's multiple humans? @penguin_todo_multi_humans.md
    # I suppose we could just have a human_id and then we can have multiple humans that way for now.
    async def human_reply(
        self,
        agent_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: Optional[Dict[str, Any]] = None,
        channel: Optional[str] = None,
    ) -> bool:
        """Send a human-authored reply to an agent via MessageBus."""
        return await self.core.human_reply(
            agent_id,
            content,
            message_type=message_type,
            metadata=metadata,
            channel=channel,
        )

    async def get_telemetry_summary(self) -> Dict[str, Any]:
        """Fetch aggregated telemetry summary."""
        return await self.core.get_telemetry_summary()

    def get_conversation_history(
        self,
        conversation_id: str,
        *,
        include_system: bool = True,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve detailed conversation history annotated with agent metadata."""
        return self.core.get_conversation_history(
            conversation_id,
            include_system=include_system,
            limit=limit,
        )

    # Utility Methods
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """End active streams and release the core owned by this client once."""
        async with self._lifecycle:
            core, self._core = self._core, None
            self._initialized = False
            if core is None:
                return
            streams, self._streams = self._streams, set()
            try:
                await asyncio.gather(*(stream.close() for stream in streams))
            finally:
                cleanup = getattr(core, "cleanup", None)
                if callable(cleanup):
                    await cleanup()
                else:
                    await close_owned_core(core)

    async def __aenter__(self):
        """Async context manager entry."""
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.close()


# Convenience function for quick setup
async def create_client(
    model: Optional[str] = None,
    provider: Optional[str] = None,
    workspace_path: Optional[str] = None
) -> PenguinClient:
    """Create and initialize a Penguin client.
    
    Args:
        model: Model to use (optional)  
        provider: Provider to use (optional)
        workspace_path: Workspace directory (optional)
        
    Returns:
        Initialized PenguinClient
    """
    client = PenguinClient(
        model=model,
        provider=provider,
        workspace_path=workspace_path
    )
    await client.initialize()
    return client
