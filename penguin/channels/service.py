"""Run one prepared chat turn for a verified channel binding or local UI."""

from __future__ import annotations

import asyncio
import inspect
import logging
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import KW_ONLY, dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.core_runtime import process_lifecycle
from penguin.core_runtime.conversation_gate import SessionRequestGate
from penguin.integrations.mcp.operator import delegated_mcp_scope
from penguin.llm.contracts import LLMProviderError
from penguin.llm.provider_events import failure_result, public_provider_error
from penguin.prompt.workspace import without_workspace_notes
from penguin.security.approval_owner import (
    approval_owner_scope,
    isolated_approval_owner,
)
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.session_paths import is_session_id
from penguin.system.task_cancellation import preserve_cancellation
from penguin.utils.errors import LLMEmptyResponseError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from penguin.core import PenguinCore
    from penguin.llm.api_client import APIClient
    from penguin.llm.model_config import ModelConfig

    Fragment = Callable[[str, str], Awaitable[None]]
    Retry = Callable[[dict[str, Any]], Awaitable[None]]

__all__ = ["ChatPolicyError", "ChatService", "ChatTurn"]

logger = logging.getLogger(__name__)


class ChatPolicyError(ValueError):
    """The selected runtime cannot enforce the caller's requested turn policy."""


@dataclass(frozen=True, slots=True)
class ChatTurn:
    """Trusted, prepared turn. Never build the scope from message payload fields.

    Image paths point to files staged and validated by the channel adapter.
    Context files are local file reads and need a tool-enabled binding. Model
    and client overrides are pre-resolved by the caller for this request.
    """

    text: str
    scope: ExecutionContext
    _: KW_ONLY
    client_message_id: str | None = None
    context: dict[str, Any] | None = None
    context_files: tuple[str, ...] = ()
    image_paths: tuple[str, ...] = ()
    max_iterations: int | None = None
    streaming: bool = True
    tools_enabled: bool = False
    model_config: ModelConfig | None = None
    api_client: APIClient | None = None

    def _input(self) -> dict[str, Any]:
        data: dict[str, Any] = {"text": self.text}
        if self.client_message_id and self.client_message_id.strip():
            data["client_message_id"] = self.client_message_id.strip()
        if self.image_paths:
            data["image_paths"] = list(self.image_paths)
        return data


def _scope(turn: ChatTurn, *, channel: bool) -> ExecutionContext:
    scope = turn.scope
    sid = scope.session_id or scope.conversation_id
    for value in (scope.session_id, scope.conversation_id):
        if value is not None and (not is_session_id(value) or value != sid):
            raise ChatPolicyError("Invalid or conflicting session binding")
    if channel and not sid:
        raise ChatPolicyError("Channel chat requires a bound session")
    if type(turn.tools_enabled) is not bool:
        raise ChatPolicyError("Expected an explicit tool policy")
    return replace(
        scope,
        session_id=sid,
        conversation_id=sid,
        request_id=scope.request_id or uuid4().hex,
        approval_policy=deepcopy(scope.approval_policy),
        require_existing_session=channel or scope.require_existing_session,
    )


def _tool_free(core: PenguinCore) -> bool:
    """Require a known single-turn contract or an explicit adapter guarantee."""
    if not callable(getattr(core, "process", None)):
        return False
    if getattr(core, "supports_tool_free_chat", False) is True:
        return True
    from penguin.core_runtime.process_facade import ProcessCoreFacade

    engine = getattr(core, "engine", None)
    single = getattr(engine, "run_single_turn", None)
    if (
        not engine
        or getattr(core.process, "__func__", None) is not ProcessCoreFacade.process
        or not callable(single)
    ):
        return False
    try:
        return "tools_enabled" in inspect.signature(single).parameters
    except (TypeError, ValueError):
        return False


def _channel_policy(
    core: PenguinCore, turn: ChatTurn, scope: ExecutionContext, owner: str | None
) -> None:
    if owner is not None and (not isinstance(owner, str) or not owner.strip()):
        raise ChatPolicyError("Expected a verified approval owner")
    if not turn.tools_enabled:
        if turn.context_files:
            raise ChatPolicyError("Tool-free chat cannot load local context files")
        if not _tool_free(core):
            raise ChatPolicyError("Tool-free chat is unavailable")
        return
    if (
        not owner
        or not (
            scope.permission_mode in ("read_only", "workspace", "full_access")
            or (isinstance(scope.approval_policy, dict) and scope.approval_policy)
        )
        or getattr(getattr(core, "runtime_config", None), "security_enabled", None)
        is not True
    ):
        raise ChatPolicyError("Channel tools require active, explicit permissions")


@asynccontextmanager
async def _reserve(core: PenguinCore, scope: ExecutionContext) -> AsyncIterator[None]:
    """Reserve the real task through dispatch, allowing a pre-admitted holder."""
    sid = scope.session_id
    gate = process_lifecycle.get_session_request_gate(core, sid)
    task = asyncio.current_task()
    reserved = False
    if isinstance(gate, SessionRequestGate):
        if gate.turn and gate.turn.writer is task:
            raise ChatPolicyError("Cannot recursively call the current chat turn")
        reserved = gate.holder is task or bool(gate.turn and gate.turn.borrower is task)
    tracked = task not in process_lifecycle.session_tasks(
        core, sid
    ) and process_lifecycle.track_session_task(core, sid, task)
    try:
        async with nullcontext() if reserved else gate:
            yield
    finally:
        if tracked:
            process_lifecycle.untrack_session_task(core, sid, task)


class ChatService:
    """Serialize prepared turns, preserve cancellation and drop stale callbacks."""

    def __init__(self, core: PenguinCore) -> None:
        self.core = core

    async def process(
        self,
        turn: ChatTurn,
        *,
        on_fragment: Fragment | None = None,
        on_retry: Retry | None = None,
        approval_owner: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch a verified channel binding with independent operator state.

        A channel without a verified principal gets a fresh, isolated owner.
        Cancellation propagates to the caller after cleanup. No background
        producer outlives the task awaiting this method.
        """
        scope = _scope(turn, channel=True)
        _channel_policy(self.core, turn, scope, approval_owner)
        authority = (
            approval_owner_scope(approval_owner)
            if approval_owner
            else isolated_approval_owner()
        )
        token = preserve_cancellation.set(True)
        try:
            with authority, delegated_mcp_scope(), without_workspace_notes():
                async with _reserve(self.core, scope):
                    _channel_policy(self.core, turn, scope, approval_owner)
                    return await self._run(turn, scope, on_fragment, on_retry)
        finally:
            preserve_cancellation.reset(token)

    async def process_admitted(
        self,
        turn: ChatTurn,
        *,
        on_fragment: Fragment | None = None,
        on_retry: Retry | None = None,
    ) -> dict[str, Any]:
        """Run an existing interactive request under its exact active grants."""
        if get_current_execution_context() != turn.scope:
            raise ChatPolicyError("No matching active request scope")
        scope = _scope(turn, channel=False)
        async with _reserve(self.core, scope):
            return await self._run(turn, scope, on_fragment, on_retry)

    async def _run(
        self,
        turn: ChatTurn,
        scope: ExecutionContext,
        on_fragment: Fragment | None,
        on_retry: Retry | None,
    ) -> dict[str, Any]:
        active = True
        bus = getattr(self.core, "event_bus", None)
        observe = bool(
            scope.session_id
            and on_retry
            and callable(getattr(bus, "subscribe", None))
            and callable(getattr(bus, "unsubscribe", None))
        )

        async def fragment(chunk: str, message_type: str = "assistant") -> None:
            if active and on_fragment is not None:
                await on_fragment(chunk, message_type)

        async def retry(name: str, event: Any) -> None:
            if (
                not active
                or on_retry is None
                or name != "opencode_event"
                or not isinstance(event, dict)
                or event.get("type") != "provider.retry"
            ):
                return
            data = event.get("properties")
            if (
                not isinstance(data, dict)
                or data.get("sessionID") != scope.session_id
                or data.get("requestID") != scope.request_id
            ):
                return
            safe = public_provider_error(
                {"status": "provider_recoverable_error", "error": data}
            )
            if safe is None:
                return
            if data.get("category") in ("reservation", "empty_response"):
                safe["category"] = data["category"]
            for private in ("message", "partial_output", "retryable"):
                safe.pop(private, None)
            safe.update(
                sessionID=scope.session_id, requestID=scope.request_id, recoverable=True
            )
            await on_retry(safe)

        context = turn.context
        if not turn.tools_enabled:
            context = {**(context or {}), "tools_enabled": False}
        if observe:
            try:
                bus.subscribe("opencode_event", retry)
            except Exception:
                logger.warning("Could not listen for provider retries")
                observe = False
        try:
            with execution_context_scope(scope):
                return await self.core.process(
                    input_data=turn._input(),
                    context=context,
                    conversation_id=scope.conversation_id,
                    agent_id=scope.agent_id,
                    max_iterations=turn.max_iterations,
                    context_files=list(turn.context_files),
                    streaming=turn.streaming,
                    stream_callback=fragment if on_fragment else None,
                    api_client_override=turn.api_client,
                    model_config_override=turn.model_config,
                    **({"multi_step": False} if not turn.tools_enabled else {}),
                )
        except (LLMProviderError, LLMEmptyResponseError) as exc:
            return failure_result(exc)
        finally:
            active = False
            if observe:
                try:
                    bus.unsubscribe("opencode_event", retry)
                except Exception:
                    logger.warning("Could not release provider retry listener")
