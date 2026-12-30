"""One tool-free Engine turn on a fresh transcript for an approved schedule."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from penguin.prompt.workspace import without_workspace_notes
from penguin.runtime.automation_policy import AutomationOutcome
from penguin.runtime.automations import _reported_cost
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.message_bus import MessageBus, ProtocolMessage
from penguin.system.state import MessageCategory, Session

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.system.state import Message

    from .models import ScheduledJob
    from .store import Claim

__all__ = ["EngineDispatch"]


class _Transcript(ConversationSystem):
    """Suppress automatic message fan-out. Only the outcome reference is published."""

    def add_message(
        self,
        role: str,
        content: Any,
        category: MessageCategory | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Message:
        return super().add_message(
            role,
            content,
            category,
            {**(metadata or {}), "visibility": "internal"},
            **kwargs,
        )


class _Manager:
    """A fresh in-memory conversation, never the interactive manager's active view."""

    def __init__(self, client: Any, session: Session, workspace: Path) -> None:
        self.workspace_path = workspace
        self.core = None
        self.api_client = client
        self.model_config = client.model_config
        self.context_window = ContextWindowManager(
            model_config=self.model_config, api_client=client
        )
        self.conversation = _Transcript(
            context_window_manager=self.context_window,
            system_prompt=client.system_prompt or "",
        )
        self.conversation.session = session

    def get_current_session(self) -> Session:
        return self.conversation.session

    def get_current_context_window(self) -> ContextWindowManager:
        return self.context_window


def _complete(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and not result.get("error")
        and not result.get("action_results")
        and result.get("finish_reason") == "stop"
        and result.get("status") in (None, "success", "completed", "succeeded")
        and isinstance(result.get("assistant_response"), str)
        and bool(result["assistant_response"].strip())
    )


class EngineDispatch:
    """Restrict unattended monitoring to the configured primary agent."""

    def __init__(self, core: Any, workspace: Path) -> None:
        self.core = core
        self.workspace = workspace

    def _components(self, job: ScheduledJob) -> tuple[Any, Any] | None:
        engine = getattr(self.core, "engine", None)
        if engine is None or job.agent_id != engine.default_agent_id:
            return None
        agent = engine.get_agent(job.agent_id)
        if agent is None or agent.agent_id != job.agent_id:
            return None
        client = agent.api_client or engine.api_client
        model = getattr(client, "model_config", None)
        if (
            getattr(model, "provider", None),
            getattr(model, "model", None),
            getattr(model, "api_base", None),
        ) != (job.provider, job.model, job.api_base):
            return None
        conversation = getattr(agent.conversation_manager, "conversation", None)
        store = getattr(conversation, "session_manager", None)
        if not callable(getattr(store, "save_session", None)):
            return None
        return client, store

    def available(self, job: ScheduledJob) -> bool:
        """No agent fallback or implicit model switch may consume the reservation."""
        return self._components(job) is not None

    async def execute(
        self,
        claim: Claim,
        run_id: str,
        session_id: str,
        prompt: str,
    ) -> AutomationOutcome:
        """Deliver exactly one cycle. Refuse tools, subagents and private memory."""
        job = claim.job
        components = self._components(job)
        if components is None:
            return AutomationOutcome("failed", 0)
        client, store = components
        engine = self.core.engine
        session = Session(
            id=session_id,
            metadata={
                "scheduled": True,
                "schedule_id": job.id,
                "run_id": run_id,
                "agent_id": job.agent_id,
                "title": f"Scheduled report · {job.id}",
            },
        )
        root = str(self.workspace)
        scope = ExecutionContext(
            request_id=f"scheduled_{claim.id}",
            session_id=session_id,
            conversation_id=session_id,
            agent_id=job.agent_id,
            directory=root,
            project_root=root,
            workspace_root=root,
            permission_mode="read_only",
            agent_mode="plan",
            subagents_enabled=False,
            allowed_roots=(root,),
        )
        with without_workspace_notes(), execution_context_scope(scope):
            manager = _Manager(client, session, self.workspace)
            engine.prime_scoped_conversation_manager(job.agent_id, manager)
            key = (scope.request_id, job.agent_id)
            try:
                result = await engine.run_single_turn(
                    prompt,
                    tools_enabled=False,
                    streaming=False,
                    agent_id=job.agent_id,
                    api_client_override=client,
                    model_config_override=client.model_config,
                )
            finally:
                # A cancelled or failed preflight may never adopt its primed view.
                engine._pending_scoped_conversation_managers.pop(key, None)
        usage = result.get("usage") if isinstance(result, dict) else None
        cost = _reported_cost(usage)
        if not _complete(result) or manager.get_current_session() is not session:
            return AutomationOutcome("failed", cost)
        # Expose only the final answer in human history after a confirmed finish.
        if (
            not session.messages
            or session.messages[-1].role != "assistant"
            or session.messages[-1].content != result["assistant_response"]
        ):
            return AutomationOutcome("failed", cost)
        session.messages[-1].metadata.pop("visibility", None)
        if not await asyncio.to_thread(store.save_session, session):
            return AutomationOutcome("failed", cost)
        return AutomationOutcome("succeeded", cost)

    async def deliver(self, claim: Claim, run_id: str, session_id: str) -> bool:
        """Publish a local pointer. Never broadcast prompt text or model output."""
        bus = getattr(self.core, "message_bus", None) or MessageBus.get_instance()
        return await bus.send(
            ProtocolMessage(
                sender=claim.job.agent_id,
                recipient="human",
                message_type="status",
                channel="scheduler",
                message_id=claim.id,
                session_id=session_id,
                content={
                    "job_id": claim.job.id,
                    "run_id": run_id,
                    "status": "succeeded",
                },
            )
        )
