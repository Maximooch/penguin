"""Resume explicitly claimed engine tasks without repeating an accepted request."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.system.execution_context import get_current_execution_context

from .background_checkpoint import (
    BackgroundCheckpoint,
    BackgroundRecoveryError,
    CheckpointStore,
    claim_checkpoint,
    require_response_id,
    transcript_hash,
)
from .background_effects import capture_effects, check_history, note_outcome
from .contracts import stable_payload_hash

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.tools.runtime import ToolCall, ToolResult

    from .openai_spending import Spending

__all__ = [
    "BackgroundTask",
    "active_background_task",
    "bind_background_task",
    "is_native_background",
    "new_background_task",
    "policy_hash",
    "require_task_transport",
]

_ACTIVE_TASK: ContextVar[BackgroundTask | None] = ContextVar(
    "penguin_background_task", default=None
)


def active_background_task() -> BackgroundTask | None:
    """Return only the checkpoint bound during the current provider call."""
    return _ACTIVE_TASK.get()


@contextmanager
def bind_background_task(task: BackgroundTask | None) -> Iterator[None]:
    token = _ACTIVE_TASK.set(task)
    try:
        yield
    finally:
        _ACTIVE_TASK.reset(token)


def require_task_transport(background: bool) -> None:
    """A changed route must never turn retrieval into a fresh foreground request."""
    if active_background_task() is not None and not background:
        raise BackgroundRecoveryError("Background task transport changed")


def is_native_background(client: Any) -> bool:
    """Keep recovery out of subscription, compatible and ordinary foreground calls."""
    if os.getenv("PENGUIN_OPENAI_TRANSPORT", "http").strip().lower() != "background":
        return False
    handler = getattr(client, "client_handler", None)
    return (
        getattr(handler, "provider", None) == "openai"
        and callable(getattr(handler, "_peek_oauth_record_for_prepare", None))
        and handler._peek_oauth_record_for_prepare() is None
    )


def policy_hash(settings: Any) -> str:
    """Bind the workspace, original stop policy and cost configuration."""
    context = get_current_execution_context()
    return stable_payload_hash(
        [
            [
                getattr(context, key, None)
                for key in (
                    "directory",
                    "project_root",
                    "workspace_root",
                    "agent_id",
                    "agent_mode",
                    "permission_mode",
                    "approval_policy",
                    "subagents_enabled",
                    "allowed_roots",
                )
            ],
            getattr(settings, "wall_clock_stop_seconds", None),
            getattr(settings, "token_budget_stop_enabled", False),
            {
                key: value
                for key, value in os.environ.items()
                if key.startswith("PENGUIN_OPENAI_")
                and (
                    key.endswith("_USD_PER_MILLION_TOKENS")
                    or key.endswith("_TASK_LIMIT_USD")
                    or key.endswith("_RATES_JSON")
                )
            },
        ]
    )


def _account_hash(client: Any) -> str:
    headers = getattr(client, "default_headers", {}) or {}
    return stable_payload_hash(
        [
            getattr(client, "api_key", None),
            str(getattr(client, "base_url", "")),
            getattr(client, "organization", None),
            getattr(client, "project", None),
            headers.get("OpenAI-Account"),
        ]
    )


def _payload(response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        return response
    dump = getattr(response, "model_dump", None)
    return dump(mode="json") if callable(dump) else vars(response)


def _bill(payload: dict[str, Any]) -> dict[str, Any]:
    usage = payload.get("usage") or {}
    details = usage.get("input_tokens_details") or {}
    return {
        "id": payload["id"],
        "model": payload.get("model"),
        "service_tier": payload.get("service_tier"),
        "status": payload.get("status"),
        "usage": {
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "input_tokens_details": {"cached_tokens": details.get("cached_tokens", 0)},
        },
    }


@dataclass(slots=True, repr=False)
class BackgroundTask:
    """A local claim covering every provider request and tool effect of one task."""

    store: CheckpointStore
    state: BackgroundCheckpoint
    conversation: Any
    resuming: bool = False
    existing_assistant: bool = False
    restore_effects: bool = False
    supplied_response_id: str | None = None
    _bill: dict[str, Any] | None = field(default=None, init=False)
    _restored_spending: bool = field(default=False, init=False)
    _terminal_failure: bool = field(default=False, init=False)
    _closed: bool = field(default=False, init=False)

    def checked_session(self) -> Any:
        """Reject a changed target or an owner invalidated by delete or replace."""
        session = self.conversation.session
        if (
            self._closed
            or session.id != self.state.session_id
            or session.created_at != self.state.session_created_at
        ):
            raise BackgroundRecoveryError("Background task session changed")
        self.conversation.session_manager.require_writable_session(session)
        return session

    def check_account(self, client: Any) -> None:
        if not getattr(client, "api_key", None):
            raise BackgroundRecoveryError("No native API credential for this task")
        owner = _account_hash(client)
        if self.state.account_hash and self.state.account_hash != owner:
            raise BackgroundRecoveryError("Background task account or endpoint changed")
        self.state.account_hash = owner

    def restore_spending(self, spending: Spending) -> None:
        if not self._restored_spending:
            for bill in self.state.billing:
                spending.record(bill)
            self._restored_spending = True

    def restore_loop(self, loop: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Carry forward response limits and already-delivered action results."""
        if not self.resuming:
            return {}, []
        for name, value in self.state.loop.items():
            if name in vars(loop) and name not in {"process_wait_guard", "inspections"}:
                setattr(loop, name, value)
        prior = {
            message.metadata["tool_call_id"]: message
            for message in self.checked_session().messages[: self.state.cursor]
            if message.role == "tool" and message.metadata.get("tool_call_id")
        }
        actions = []
        for call_id in self.state.prior_actions:
            message = prior.get(call_id)
            if message is not None:
                actions.append(
                    {
                        "action": message.metadata["action_type"],
                        "result": message.content,
                        "status": message.metadata.get("status"),
                        "tool_call_id": call_id,
                        "tool_arguments": message.metadata.get("tool_arguments"),
                    }
                )
        return dict(self.state.usage), actions

    def before_step(
        self,
        iteration: int,
        usage: dict[str, Any],
        actions: list[dict[str, Any]],
        loop: Any,
    ) -> None:
        state = self.state
        session = self.checked_session()
        if self.resuming and iteration == state.iteration:
            return
        if self._bill is not None:
            state.billing.append(self._bill)
            self._bill = None
        self.resuming = self.existing_assistant = self.restore_effects = False
        self.supplied_response_id = None
        self._terminal_failure = False
        state.iteration = iteration
        state.usage = dict(usage)
        state.loop = {
            key: value
            for key, value in vars(loop).items()
            if isinstance(value, (int, str, bool)) or value is None
        }
        state.prior_actions = [
            action["tool_call_id"]
            for action in actions
            if isinstance(action, dict) and isinstance(action.get("tool_call_id"), str)
        ]
        state.cursor = len(session.messages)
        state.history_hash = transcript_hash(session, state.cursor)
        state.request_id = ""
        state.response_id = state.response_hash = state.answer_hash = None
        state.effects = {}

    def before_request(
        self, client: Any, request: dict[str, Any], resume_id: str | None
    ) -> str | None:
        """Persist intent before dispatch. Any retry may only retrieve the same ID."""
        session = self.checked_session()
        self.check_account(client)
        state = self.state
        if request.get("model") != state.model:
            raise BackgroundRecoveryError("Background task model changed")
        if state.request_id:
            known = state.response_id or self.supplied_response_id
            if not known or (resume_id and resume_id != known):
                raise BackgroundRecoveryError(
                    "Background request acceptance is uncertain"
                )
            return require_response_id(known)
        if resume_id:
            raise BackgroundRecoveryError("Unclaimed background response")
        if not self.conversation.session_manager.save_session(session):
            raise BackgroundRecoveryError("Could not save the task before submission")
        state.request_id = uuid4().hex
        request["metadata"] = {
            **(request.get("metadata") or {}),
            "penguin_task_step": state.request_id,
        }
        self.store.write(state)
        return None

    def accepted(self, response: Any) -> None:
        """Verify explicitly supplied IDs before permitting recovery or new effects."""
        self.checked_session()
        payload = _payload(response)
        response_id = require_response_id(payload.get("id"))
        marker = (payload.get("metadata") or {}).get("penguin_task_step")
        if (
            (self.state.response_id and response_id != self.state.response_id)
            or (marker is not None and marker != self.state.request_id)
            or (self.supplied_response_id and marker != self.state.request_id)
        ):
            raise BackgroundRecoveryError("Unrelated background response")
        self.state.response_id = response_id
        self.store.write(self.state)

    def returned(self, response: Any) -> None:
        """Remember identities and usage only, leaving provider replay on its server."""
        payload = _payload(response)
        marker = (payload.get("metadata") or {}).get("penguin_task_step")
        if marker is not None and marker != self.state.request_id:
            raise BackgroundRecoveryError("Unrelated background response")
        check_history(self.state, self.checked_session())
        if payload.get("status") != "completed":
            self._terminal_failure = payload.get("status") in {
                "failed",
                "cancelled",
                "incomplete",
            }
            if not self._terminal_failure:
                raise BackgroundRecoveryError("Unknown background response status")
            return
        output = payload.get("output")
        if not isinstance(output, list) or not all(
            isinstance(item, dict) for item in output
        ):
            raise BackgroundRecoveryError("Invalid background response output")
        effects = capture_effects(output)
        digest = stable_payload_hash(output)
        if self.state.response_hash and self.state.response_hash != digest:
            raise BackgroundRecoveryError("Retrieved background response changed")
        if not self.state.response_hash:
            self.state.effects = effects
            self.state.response_hash = digest
            text = "".join(
                part.get("text", "")
                for item in output
                if item.get("type") == "message"
                for part in item.get("content", [])
                if part.get("type") == "output_text"
            )
            self.state.answer_hash = stable_payload_hash(text)
            self.store.write(self.state)
        self._bill = _bill(payload)

    def journal(self, session: Any, call: ToolCall, result: ToolResult | None) -> None:
        if self.checked_session() is not session:
            raise BackgroundRecoveryError("Cannot journal a tool from another task")
        if note_outcome(self.state, call, result):
            self.store.write(self.state)

    def finish(self, result: dict[str, Any]) -> None:
        """Retain ambiguous failures for inspection until the task settles."""
        if not self.state.request_id:
            return
        if not self._terminal_failure and (
            self._bill is None
            or result.get("status")
            in {
                "error",
                "provider_error",
                "provider_recoverable_error",
                "tool_delivery_unknown",
                "tool_delivery_conflict",
                "tool_delivery_unavailable",
            }
        ):
            result["recovery"] = {
                "task_id": self.state.task_id,
                "session_id": self.state.session_id,
                "response_id": self.state.response_id,
            }
            return
        if not self.conversation.session_manager.save_session(self.checked_session()):
            raise BackgroundRecoveryError("Could not save completed background task")
        self.store.complete()

    def close(self) -> None:
        self._closed = True


@contextmanager
def new_background_task(
    manager: Any,
    api_client: Any,
    *,
    agent_id: str,
    settings: Any,
    metadata: dict[str, Any],
    phrases: list[str],
    token_budget: int | None,
) -> Iterator[BackgroundTask | None]:
    """Claim managed background tasks only. No storage for other providers."""
    if not is_native_background(api_client):
        yield None
        return
    conversation = manager.conversation
    session = conversation.session
    with claim_checkpoint(conversation.session_manager, session) as store:
        if store.read() is not None:
            raise BackgroundRecoveryError(
                "A background task already needs reconciliation"
            )
        state = BackgroundCheckpoint(
            session_id=session.id,
            session_created_at=session.created_at,
            agent_id=agent_id,
            task_id=metadata["id"],
            task_name=metadata["name"],
            prompt_id="",
            context_hash=stable_payload_hash(metadata["context"]),
            started_at=metadata["start_time"],
            model=api_client.model_config.model,
            max_iterations=metadata["max_iterations"],
            token_budget=token_budget,
            completion_phrases=phrases,
            policy_hash=policy_hash(settings),
        )
        task = BackgroundTask(store, state, conversation)
        try:
            yield task
        finally:
            task.close()
