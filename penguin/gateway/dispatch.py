"""Route normalized channel requests to the existing session-scoped Engine."""

from __future__ import annotations

import hashlib
import re
from contextlib import AsyncExitStack, nullcontext
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.core_runtime.process_lifecycle import get_session_request_gate
from penguin.core_runtime.session_lookup import (
    find_session_store,
    load_without_switching,
)
from penguin.gateway.channels import (
    ChannelAdapter,
    CLIAdapter,
    DeliveryConfig,
    GatewayError,
    InboundContext,
    OutboundMessage,
    ScheduledResult,
    WebhookAdapter,
    session_prefix,
)
from penguin.runtime.attempts import active_run
from penguin.system.bootstrap import main_session
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.message_bus import MessageBus, ProtocolMessage
from penguin.system.state import Message, MessageCategory
from penguin.system.task_cancellation import preserve_cancellation

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["Dispatcher"]

_COMPLETED = (None, "completed", "success", "implicit_completion", "completion_phrase")
_TASK_DEFAULTS = {
    "done": "Task finished and is ready for review.",
    "blocked": "Task blocked.",
    "partial": "Task partially completed.",
}


class Dispatcher:
    """Own channel lifecycle, session namespaces and delivery acknowledgements."""

    def __init__(self, core: Any, project: Path, bus: MessageBus) -> None:
        self.core = core
        self.project = project.resolve()
        self.bus = bus
        self.channels: dict[str, ChannelAdapter] = {}
        self.cli = CLIAdapter()
        self.register("cli", self.cli)
        self.register("webhook", WebhookAdapter())
        self._stack = AsyncExitStack()
        self.active: dict[str, str] = {}

    def register(self, name: str, adapter: ChannelAdapter) -> None:
        """Add a channel before startup, protecting built-in names and job IDs."""
        if (
            name in self.channels
            or name == "job"
            or not re.fullmatch("[a-z][a-z0-9-]{0,31}", name)
        ):
            raise ValueError(f"Invalid or duplicate channel: {name}")
        self.channels[name] = adapter

    async def start(self) -> None:
        """Start adapters together or roll back already-open resources."""
        async with AsyncExitStack() as stack:
            for adapter in self.channels.values():
                await adapter.start()
                stack.push_async_callback(adapter.stop)
            self._stack = stack.pop_all()

    async def stop(self) -> None:
        """Close adapters in reverse startup order."""
        await self._stack.aclose()

    def session_id(self, channel: str, request: InboundContext) -> str:
        """Make thread IDs stable across restarts and distinct across trust domains."""
        prefix = session_prefix(self.project, channel, request.agent_id)
        supplied = request.session_id
        if channel == "job" or not supplied:
            return prefix + uuid4().hex
        if supplied.startswith("gw_"):
            if not supplied.startswith(prefix) or not re.fullmatch(
                r"[0-9a-f]{32}", supplied[len(prefix) :]
            ):
                raise GatewayError(
                    "Session belongs to another channel or agent",
                    code="INVALID_SESSION",
                )
            return supplied
        return prefix + hashlib.sha256(supplied.encode()).hexdigest()[:32]

    async def request(self, channel: str, request: InboundContext) -> OutboundMessage:
        """Run a turn and return only the originating transport's reply."""
        adapter = self.channels.get(channel)
        if adapter is None:
            raise GatewayError("Unknown channel", code="UNKNOWN_CHANNEL")
        session_id = self.session_id(channel, request)
        response = await self.run(channel, request, session_id)
        acknowledgement = await adapter.send(response)
        if not acknowledgement.delivered:
            raise GatewayError("No channel reply", code="DELIVERY_FAILED")
        return acknowledgement.reply or response

    async def run(
        self, channel: str, request: InboundContext, session_id: str
    ) -> OutboundMessage:
        """Run once behind the same per-session gate as FastAPI chat requests."""
        agent = request.agent_id
        scope = ExecutionContext(
            session_id=session_id,
            conversation_id=session_id,
            agent_id=agent,
            request_id=f"gateway:{uuid4().hex}",
            project_root=str(self.project),
            directory=str(self.project),
            workspace_root=str(self.core.config.workspace_path),
            permission_mode="read_only" if channel == "webhook" else None,
            subagents_enabled=False if channel == "webhook" else None,
        )
        gate = get_session_request_gate(self.core, session_id)
        async with gate:
            self.active[session_id] = agent
            token = preserve_cancellation.set(True)
            try:
                await self.bus.publish(
                    ProtocolMessage(
                        sender=channel,
                        recipient=agent,
                        channel=channel,
                        content=None,
                        message_type="gateway.request",
                        session_id=session_id,
                        message_id=scope.request_id,
                    )
                )
                self._check_available(channel, agent)
                private = (
                    main_session(session_id) if channel == "cli" else nullcontext()
                )
                with execution_context_scope(scope), private:
                    result = await self.core.process(
                        input_data={"text": request.text},
                        agent_id=agent,
                        conversation_id=session_id,
                        streaming=False,
                        context={"task_mode": True} if channel == "job" else None,
                    )
                text = self._response(result, channel, session_id, agent)
                await self.bus.publish(
                    ProtocolMessage(
                        sender=agent,
                        recipient=channel,
                        channel=channel,
                        content=None,
                        message_type="gateway.response",
                        session_id=session_id,
                        message_id=scope.request_id,
                    )
                )
                if channel == "job" and (run_id := active_run()):
                    return ScheduledResult(
                        session_id=session_id,
                        agent_id=agent,
                        text=text,
                        run_id=run_id,
                        review_required=result.get("status") == "pending_review",
                    )
                return OutboundMessage(session_id=session_id, agent_id=agent, text=text)
            except Exception:
                # Report the failure without exposing prompts or provider exceptions.
                await self.bus.publish(
                    ProtocolMessage(
                        sender=agent,
                        recipient=channel,
                        channel=channel,
                        content=None,
                        message_type="gateway.error",
                        session_id=session_id,
                        message_id=scope.request_id,
                    )
                )
                raise
            finally:
                self.active.pop(session_id, None)
                preserve_cancellation.reset(token)

    def _check_available(self, channel: str, agent_id: str) -> None:
        """Refuse unattended webhook turns if tool policies cannot be enforced."""
        engine = self.core.engine
        agent = engine.get_agent(agent_id) if engine else None
        if agent is None:
            raise GatewayError("Agent is not registered", code="UNKNOWN_AGENT")
        if not getattr(self.core, "api_client", None) and not getattr(
            agent, "api_client", None
        ):
            raise GatewayError(
                "Configure a model before sending messages", code="NO_MODEL"
            )
        tools = self.core.tool_manager
        if channel == "webhook" and (
            not getattr(tools, "_permission_enabled", True)
            or getattr(tools, "permission_enforcer", None) is None
        ):
            raise GatewayError(
                "Enable tool permissions to receive webhooks",
                code="PERMISSIONS_DISABLED",
            )

    def _response(self, result: Any, channel: str, session_id: str, agent: str) -> str:
        """Do not advertise a partial, cancelled or failed turn as successful."""
        if (
            not isinstance(result, dict)
            or result.get("error")
            or result.get("aborted")
            or result.get("recoverable")
        ):
            raise GatewayError("Agent execution failed", code="EXECUTION_FAILED")
        status = result.get("status")
        finish = result.get("finish_status")
        if channel == "job" and status == "pending_review" and finish in _TASK_DEFAULTS:
            return self._task_outcome(result, session_id, agent, finish)
        # A budget, iteration or provider stop can include partial text.
        # Only plain replies and the Engine's completed modes may be forwarded.
        if status not in _COMPLETED or finish is not None:
            raise GatewayError("Agent execution failed", code="EXECUTION_FAILED")
        text = result.get("assistant_response")
        if not isinstance(text, str) or not text.strip():
            raise GatewayError("Agent returned no response", code="EMPTY_RESPONSE")
        return text

    def _task_outcome(
        self, result: dict[str, Any], session_id: str, agent: str, finish: str
    ) -> str:
        """Preserve a finish_task review note, even for a tool-only last turn."""
        summary = result.get("finish_summary")
        reply = result.get("assistant_response")
        if not isinstance(summary, str) or not summary.strip():
            summary = (
                reply
                if isinstance(reply, str) and reply.strip()
                else _TASK_DEFAULTS[finish]
            )
        if summary != reply:
            self._append_message(
                session_id,
                Message(
                    role="assistant",
                    content=summary,
                    category=MessageCategory.DIALOG,
                    agent_id=agent,
                    message_type="scheduled_summary",
                    metadata={"finish_status": finish},
                ),
            )
        if finish != "done":
            raise GatewayError("Task did not finish", code=f"TASK_{finish.upper()}")
        return summary

    def _append_message(self, session_id: str, message: Message) -> None:
        """Append to an already gated session without switching the active one."""
        session, manager = find_session_store(
            self.core, session_id, load_session=load_without_switching
        )
        if session is None or session.id != session_id:
            raise GatewayError("Destination session not found", code="DELIVERY_FAILED")
        session.add_message(message)
        if not manager.save_session(session):
            raise GatewayError("Could not save destination", code="DELIVERY_FAILED")

    def push_channel(self, name: str | None) -> ChannelAdapter:
        """Resolve an adapter which can accept unprompted scheduled results."""
        if not name or name not in self.channels or name in {"mcp", "webhook"}:
            raise GatewayError(
                "Unknown or request-only channel", code="UNKNOWN_CHANNEL"
            )
        return self.channels[name]

    async def deliver(self, result: OutboundMessage, delivery: DeliveryConfig) -> None:
        """Route a completed job without running the receiving agent or retrying it."""
        metadata = {"job_id": result.job_id}
        if isinstance(result, ScheduledResult):
            metadata["run_id"] = result.run_id
        envelope = ProtocolMessage(
            sender=result.agent_id,
            recipient=delivery.target or "human",
            message_type="gateway.delivery",
            channel=delivery.channel,
            content=result.text,
            session_id=result.session_id,
            metadata=metadata,
        )
        if delivery.channel == "human":
            if not await self.bus.send(envelope, raise_on_handler_error=True):
                raise GatewayError("No human recipient", code="DELIVERY_FAILED")
            return
        if delivery.channel in {"webhook", "channel"}:
            if delivery.channel == "channel":
                adapter = self.push_channel(delivery.target)
                envelope.channel = delivery.target
            else:
                adapter = self.channels["webhook"]
            ack = await adapter.send(
                result.model_copy(update={"target": delivery.target})
            )
            if not ack.delivered:
                raise GatewayError("Delivery not acknowledged", code="DELIVERY_FAILED")
        elif delivery.target:
            async with get_session_request_gate(self.core, delivery.target):
                self._append_message(
                    delivery.target,
                    Message(
                        role="assistant",
                        content=result.text,
                        category=MessageCategory.DIALOG,
                        agent_id=result.agent_id,
                        message_type="scheduled_result",
                        metadata={
                            **metadata,
                            "source_session": result.session_id,
                        },
                    ),
                )
        envelope.content = None
        await self.bus.publish(envelope)
