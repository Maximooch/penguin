"""Agent registration, selection and message routing for Engine requests."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from penguin.engine_runtime.state import EngineAgent, EngineSettings
from penguin.llm.provider_turn import steer_active_response
from penguin.multi.mailbox import AgentMailbox
from penguin.system.execution_context import get_current_execution_context
from penguin.system.state import MessageCategory

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.engine_runtime.context import _ScopedConversationManager
    from penguin.llm.api_client import APIClient
    from penguin.system.conversation_manager import ConversationManager
    from penguin.tools import ToolManager
    from penguin.utils.parser import ActionExecutor

# MessageBus for inter-agent communication (optional import)
try:
    from penguin.system.message_bus import MessageBus, ProtocolMessage
except ImportError:
    MessageBus = None
    ProtocolMessage = None

__all__ = ["AgentEngineFacade"]

logger = logging.getLogger("penguin.engine")


class AgentEngineFacade:
    """Route messages and select the components registered for each agent."""

    def register_agent(
        self,
        *,
        agent_id: str,
        conversation_manager: ConversationManager,
        settings: EngineSettings | None = None,
        api_client: APIClient | None = None,
        tool_manager: ToolManager | None = None,
        action_executor: ActionExecutor | None = None,
    ) -> None:
        """Register or replace an agent in the Engine registry."""
        self.agents[agent_id] = EngineAgent(
            agent_id=agent_id,
            conversation_manager=conversation_manager,
            settings=settings,
            api_client=api_client,
            tool_manager=tool_manager,
            action_executor=action_executor,
        )
        if MessageBus:

            async def receive(message: Any) -> None:
                if not await self.queue_agent_message(message):
                    raise ValueError("Target agent has no active session")

            MessageBus.get_instance().register_handler(agent_id, receive)

    def get_agent(self, agent_id: str | None = None) -> EngineAgent | None:
        return self.agents.get(agent_id or self.default_agent_id)

    def list_agents(self) -> list[str]:
        return list(self.agents.keys())

    def set_default_agent(self, agent_id: str) -> None:
        if agent_id not in self.agents:
            raise KeyError(f"Agent '{agent_id}' is not registered")
        self.default_agent_id = agent_id

    def unregister_agent(self, agent_id: str) -> None:
        """Remove an agent from the registry."""
        if agent_id == self.default_agent_id:
            raise ValueError("Cannot unregister the default agent")
        self.agents.pop(agent_id, None)
        self.agent_mailbox.remove(agent_id)
        if MessageBus:
            MessageBus.get_instance().unregister_handler(agent_id)
        if self.current_agent_id == agent_id:
            self.current_agent_id = self.default_agent_id

    def get_conversation_manager(self, agent_id: str | None = None) -> Any | None:
        resolved_agent_id = agent_id or self.current_agent_id
        # HTTP preloads happen before EngineRunState exists. Never prime a
        # request with the shared default manager: concurrent loads mutate it.
        context = get_current_execution_context()
        if not resolved_agent_id and context and context.request_id:
            resolved_agent_id = self.default_agent_id
        agent = self.get_agent(resolved_agent_id)
        if not agent:
            return None
        if resolved_agent_id:
            try:
                return self._get_scoped_conversation_manager(
                    agent.conversation_manager,
                    resolved_agent_id,
                )
            except Exception:
                logger.exception(
                    "Failed to build scoped conversation manager for agent '%s'",
                    resolved_agent_id,
                )
        return agent.conversation_manager

    # ------------------------------------------------------------------
    # MessageBus integration
    # ------------------------------------------------------------------

    @property
    def agent_mailbox(self) -> AgentMailbox:
        """Return the per-engine inbox, including for legacy constructed Engines."""
        if not hasattr(self, "_agent_mailbox"):
            self._agent_mailbox = AgentMailbox()
        return self._agent_mailbox

    async def queue_agent_message(self, message: Any) -> bool:
        """Queue steering within this Engine, without cross-runtime routing."""
        if message.recipient not in self.agents:
            return False
        from penguin.multi.messaging import queue_managed_message

        managed = queue_managed_message(
            getattr(getattr(self, "tool_manager", None), "_core", None), message
        )
        if managed is not None:
            return managed
        manager = self.get_conversation_manager(message.recipient)
        session_id = self._conversation_session_id(manager)
        if not session_id:
            return False
        if steer_active_response(
            id(self), message.recipient, session_id, message.content
        ):
            return True
        self.agent_mailbox.enqueue(message.recipient, session_id, message)
        return True

    def setup_message_bus(
        self,
        ui_event_callback: Callable[[str, dict[str, Any]], Awaitable[None]]
        | None = None,
    ) -> None:
        """Register MessageBus handlers for inter-agent communication.

        Call this after Engine initialization to enable message routing.

        Args:
            ui_event_callback: Optional callback for UI events.
        """
        if not (MessageBus and ProtocolMessage):
            logger.debug("MessageBus not available, skipping setup")
            return

        try:
            bus = MessageBus.get_instance()

            async def _human_handler(msg: ProtocolMessage) -> None:
                """Forward messages to 'human' recipient to UI."""
                if ui_event_callback:
                    payload = {
                        "agent_id": msg.sender,
                        "recipient_id": msg.recipient,
                        "content": msg.content,
                        "message_type": msg.message_type,
                        "metadata": msg.metadata,
                        "session_id": msg.session_id,
                        "message_id": msg.message_id,
                    }
                    await ui_event_callback("human_message", payload)

            bus.register_handler("human", _human_handler)
            logger.debug("MessageBus human handler registered")
        except Exception as e:
            logger.debug(f"MessageBus setup failed: {e}")

    async def route_message(
        self,
        recipient_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: dict[str, Any] | None = None,
        agent_id: str | None = None,
        channel: str | None = None,
    ) -> bool:
        """Route a message to another agent or recipient via MessageBus.

        Args:
            recipient_id: Target agent or "human"
            content: Message content
            message_type: Type of message (default: "message")
            metadata: Optional metadata dict
            agent_id: Sender agent ID (defaults to current agent)
            channel: Optional channel identifier

        Returns:
            True if message was sent, False otherwise
        """
        try:
            if not (MessageBus and ProtocolMessage):
                logger.warning("MessageBus not available for routing")
                return False

            sender = agent_id or self.current_agent_id or self.default_agent_id
            session_id = None
            try:
                cm = self.get_conversation_manager(sender)
                if cm:
                    session = cm.get_current_session()
                    session_id = getattr(session, "id", None)
            except Exception:
                pass

            msg = ProtocolMessage(
                sender=sender,
                recipient=recipient_id,
                content=content,
                message_type=message_type,
                metadata=metadata or {},
                session_id=session_id,
                channel=channel,
                message_id=str(uuid.uuid4()),
            )
            if recipient_id != "human":
                return await self.queue_agent_message(msg)
            return await MessageBus.get_instance().send(msg)
        except Exception as e:
            logger.error(f"route_message failed: {e}")
            return False

    async def send_to_agent(
        self,
        agent_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: dict[str, Any] | None = None,
        channel: str | None = None,
    ) -> bool:
        """Send a message to an agent."""
        return await self.route_message(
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
        metadata: dict[str, Any] | None = None,
        channel: str | None = None,
    ) -> bool:
        """Send a message to the human (UI)."""
        return await self.route_message(
            "human",
            content,
            message_type=message_type,
            metadata=metadata,
            channel=channel,
        )

    async def human_reply(
        self,
        agent_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: dict[str, Any] | None = None,
        channel: str | None = None,
    ) -> bool:
        """Send a reply from human to an agent.

        This forces the sender identity to "human" in the envelope.
        """
        try:
            if not (MessageBus and ProtocolMessage):
                # Fallback: add as user message to the conversation
                cm = self.get_conversation_manager(agent_id)
                if cm and cm.conversation:
                    cm.conversation.add_message(
                        role="user",
                        content=content,
                        category=MessageCategory.DIALOG,
                        metadata={"via": "human_reply", **(metadata or {})},
                        message_type=message_type,
                    )
                    cm.save()
                return True

            session_id = None
            try:
                cm = self.get_conversation_manager(agent_id)
                if cm:
                    session = cm.get_current_session()
                    session_id = getattr(session, "id", None)
            except Exception:
                pass

            msg = ProtocolMessage(
                sender="human",
                recipient=agent_id,
                content=content,
                message_type=message_type,
                metadata=metadata or {},
                session_id=session_id,
                channel=channel,
            )
            return await MessageBus.get_instance().send(msg)
        except Exception as e:
            logger.error(f"human_reply failed: {e}")
            return False

    def _resolve_components(
        self, agent_id: str | None = None
    ) -> tuple[
        ConversationManager | _ScopedConversationManager,
        APIClient,
        ToolManager,
        ActionExecutor,
    ]:
        """Return (conversation_manager, api_client, tool_manager, action_executor)
        for the target agent, falling back to Engine shared instances.
        """
        agent = self.get_agent(agent_id)
        if agent is None:
            # Fallback to defaults for safety
            cm = self.conversation_manager
            if agent_id:
                try:
                    cm = self._get_scoped_conversation_manager(cm, agent_id)
                except Exception:
                    logger.exception(
                        "Failed to build scoped conversation manager for agent '%s'",
                        agent_id,
                    )
            return (
                cm,
                self._get_runtime_api_client(),
                self.tool_manager,
                self.action_executor,
            )
        cm = agent.conversation_manager
        if agent_id:
            try:
                cm = self._get_scoped_conversation_manager(cm, agent_id)
            except Exception:
                logger.exception(
                    "Failed to build scoped conversation manager for agent '%s'",
                    agent_id,
                )
        return (
            cm,
            agent.api_client or self._get_runtime_api_client(),
            agent.tool_manager or self.tool_manager,
            agent.action_executor or self.action_executor,
        )

    async def _execute_lite_agent(
        self,
        role: str | None,
        prompt: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not role:
            return None
        coordinator = getattr(self, "coordinator", None)
        if not coordinator:
            return None
        result = await coordinator.execute_lite_agents(role, prompt, metadata=metadata)
        if result:
            result.setdefault("iterations", 0)
            result.setdefault("execution_time", 0.0)
            result.setdefault("action_results", [])
        return result

    async def _resolve_agent(
        self,
        *,
        agent_id: str | None,
        agent_role: str | None,
        prompt: str,
        context: dict[str, Any] | None = None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        if agent_id:
            if self.get_agent(agent_id) is not None:
                return agent_id, None
            logger.warning(
                "Unknown requested agent '%s'; using default agent '%s'",
                agent_id,
                self.default_agent_id,
            )
            return self.default_agent_id, None
        coordinator = getattr(self, "coordinator", None)
        if not coordinator or not agent_role:
            return self.default_agent_id, None
        selected = coordinator.select_agent(agent_role)
        if selected:
            return selected, None
        lite = await self._execute_lite_agent(agent_role, prompt, metadata=context)
        if lite is not None:
            return None, lite
        return self.default_agent_id, None
