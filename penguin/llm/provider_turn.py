"""Bind provider-specific replay and routing to one Engine step."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .background_effects import restore_results
from .background_task import bind_background_task
from .codex_routing import CURRENT_CODEX_ROUTING, CodexRouting
from .openai_continuation import Continuation
from .openai_spending import Spending
from .openrouter_reasoning import OpenRouterReplay
from .provider_transform import OPENAI_COMPATIBLE_PROVIDER, normalize_provider_name
from .runtime import prepare_native_tool_kwargs
from .tool_journal import ToolJournal

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .background_task import BackgroundTask

__all__ = [
    "ProviderRunState",
    "ProviderTurn",
    "prepare_turn_tools",
    "steer_active_response",
]

logger = logging.getLogger(__name__)


def prepare_turn_tools(model_config: Any, tool_manager: Any) -> dict[str, Any]:
    """Prepare schemas without falling back to another tool execution protocol."""
    try:
        return prepare_native_tool_kwargs(model_config, tool_manager)
    except Exception:
        logger.warning("Failed to prepare native tool schemas", exc_info=True)
        return {}


def _socket_key(engine_id: int, agent_id: str, session_id: str) -> str:
    return f"{engine_id}:{agent_id}:{session_id}"


def steer_active_response(
    engine_id: int, agent_id: str, session_id: str, content: str
) -> bool:
    """Offer steering to a bound transport before falling back to the mailbox."""
    from .openai_socket import steer_active

    return steer_active(_socket_key(engine_id, agent_id, session_id), content)


@dataclass(frozen=True, slots=True, repr=False)
class ProviderTurn:
    """The same replay view must be used for packet sizing and admitted results."""

    replay: OpenRouterReplay | None = None
    routing: CodexRouting | None = None
    recovery: BackgroundTask | None = None

    @contextmanager
    def activate(self) -> Iterator[None]:
        """Mask inherited routing for unrelated clients, including child tasks."""
        token = CURRENT_CODEX_ROUTING.set(self.routing)
        try:
            with bind_background_task(self.recovery):
                yield
        finally:
            CURRENT_CODEX_ROUTING.reset(token)

    @property
    def already_finalized(self) -> bool:
        """The accepted assistant message is already in the claimed session."""
        return bool(self.recovery and self.recovery.existing_assistant)

    async def recovered_results(
        self, manager: Any, api_client: Any
    ) -> list[dict[str, Any]] | None:
        """Return reconciled outcomes, or None when a fresh dispatch is allowed."""
        if self.recovery and self.recovery.restore_effects:
            return await restore_results(self.recovery.state, manager, api_client)
        return None

    def accept(self) -> None:
        """Record replay details only after the engine accepts this response."""
        if self.replay is None:
            return
        get_result = getattr(self.replay.client, "get_last_response_result", None)
        if callable(get_result):
            self.replay.record(get_result())


@dataclass(slots=True, repr=False)
class ProviderRunState:
    """Keep provider state local to a single run and separate per agent and model."""

    recovery: BackgroundTask | None = None
    _spending: Spending | None = None
    _routes: dict[tuple[int, str, str], CodexRouting] = field(default_factory=dict)
    _replays: dict[tuple[int, str, str, str], OpenRouterReplay] = field(
        default_factory=dict
    )

    def prepare_turn(
        self,
        *,
        model_config: Any,
        api_client: Any,
        manager: Any,
        session: Any,
        engine_id: int,
        agent_id: str,
    ) -> ProviderTurn:
        """Resolve the active provider without exposing wire state to Engine."""
        provider = normalize_provider_name(str(getattr(model_config, "provider", "")))
        conversation = manager.conversation
        session_id = getattr(session, "id", None) or ""
        key = (id(conversation), session_id, agent_id)
        if provider == "openrouter":
            model = str(getattr(model_config, "model", ""))
            replay_key = (*key, model)
            replay = self._replays.get(replay_key)
            if replay is None or replay.client is not api_client:
                replay = OpenRouterReplay(api_client)
                self._replays[replay_key] = replay
            return ProviderTurn(replay=replay)
        if provider not in {"openai", OPENAI_COMPATIBLE_PROVIDER}:
            return ProviderTurn()

        routing = self._routes.setdefault(key, CodexRouting(session_id=session_id))
        if session_id and provider == "openai":
            if hasattr(conversation, "_openai_background_id"):
                conversation._openai_background_id = None
            owner = getattr(manager, "_replay_owner", conversation)
            if hasattr(owner, "__dict__"):
                states = vars(owner).setdefault("_openai_replay", {})
                scope = (session_id, agent_id)
                if scope not in states or (self.recovery and self.recovery.resuming):
                    states.clear()
                    states[scope] = Continuation()
                # A restored assistant/tool tail is already in this packet.
                # Do not publish it again as a pending continuation prefix.
                routing.continuation = (
                    Continuation()
                    if self.recovery and self.recovery.existing_assistant
                    else states[scope]
                )
            routing.socket_key = _socket_key(engine_id, agent_id, session_id)
            if self._spending is None:
                self._spending = Spending()
            if self.recovery:
                self.recovery.restore_spending(self._spending)
            routing.spending = self._spending
            routing.checkpoint = ToolJournal(conversation, session).checkpoint
        return ProviderTurn(routing=routing, recovery=self.recovery)
