"""Validate named chat and history requests without activating a conversation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from penguin.core_runtime.session_lookup import (
    iter_session_managers,
    session_file_exists,
)
from penguin.multi.progress import child_feed_scope
from penguin.system.session_paths import is_session_id
from penguin.web.services import chat_requests

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.system.state import Session
    from penguin.web.routes import MessageRequest

__all__ = [
    "SessionAdmissionError",
    "admit_chat",
    "durable_payload",
    "lookup_receipt",
    "read_existing_session",
    "validate_ids",
]


class SessionAdmissionError(HTTPException):
    """An admission failure with a stable, top-level code for Link."""

    def __init__(self, status: int, code: str, **detail: Any) -> None:
        super().__init__(status, {"code": code, **detail})

    def response(self) -> JSONResponse:
        """Preserve the same shape for history, chat and receipt endpoints."""
        return JSONResponse(self.detail, status_code=self.status_code)


def validate_ids(*values: object) -> None:
    """Validate both ID aliases even if only one is used."""
    if any(value is not None and not is_session_id(value) for value in values):
        raise SessionAdmissionError(422, "invalid_session_id")


def read_existing_session(
    core: Any, session_id: str, *, agent_id: str | None = None, any_agent: bool = False
) -> Session:
    """Read from the intended store, including a valid backup, without activation."""
    validate_ids(session_id)
    manager = getattr(core, "conversation_manager", None)
    if any_agent:
        stores = iter_session_managers(manager)
    else:
        agents = getattr(manager, "agent_session_managers", {})
        default_id = getattr(getattr(core, "engine", None), "default_agent_id", None)
        selected = agent_id or default_id or "default"
        store = agents.get(selected)
        if store is None and (selected == "default" or not agents):
            store = getattr(manager, "session_manager", None)
        stores = [store]
    for store in stores:
        # Integrations may provide an in-memory store with no file backing.
        if store is not None and not hasattr(store, "base_path"):
            cached = getattr(store, "sessions", {}).get(session_id)
            if cached and getattr(cached[0], "id", None) == session_id:
                return cached[0]
            continue
        if not session_file_exists(store, session_id):
            continue
        read = store.read_session(session_id, refresh=True)
        if read.status == "corrupt":
            raise SessionAdmissionError(409, "session_corrupt")
        if read.session is not None:
            return read.session
    raise SessionAdmissionError(404, "session_not_found")


def _guard_runtime(expected: str | None) -> None:
    if expected is not None and expected != chat_requests.runtime_instance_id():
        raise SessionAdmissionError(
            409, "runtime_instance_changed", outcome_unknown=True
        )


async def lookup_receipt(
    core: Any, session_id: str, client_message_id: str, runtime_instance_id: str | None
) -> dict[str, Any] | JSONResponse:
    """Never suggest resubmission on a different instance without a receipt."""
    try:
        validate_ids(session_id)
        receipt = await asyncio.to_thread(
            lambda: chat_requests.get_chat_request_store(core).lookup(
                session_id, client_message_id
            )
        )
        if receipt["state"] == "absent":
            _guard_runtime(runtime_instance_id)
        return receipt
    except SessionAdmissionError as exc:
        return exc.response()


def durable_payload(request: MessageRequest) -> dict[str, Any]:
    """Use the original authority and intent for both admission and observation."""
    # The instance guard applies only to new work. Keep pre-guard receipt hashes.
    exclude = {"runtime_instance_id"}
    if request.require_existing_session is None:
        exclude.add("require_existing_session")
    return jsonable_encoder(request, exclude=exclude)


async def admit_chat(
    core: Any,
    request: MessageRequest,
    *,
    link_authenticated: bool,
    execute: Callable[[MessageRequest], Awaitable[dict[str, Any]]],
) -> dict[str, Any] | JSONResponse:
    """Admit new work only after resolving any prior durable receipt."""
    session_id = request.session_id or request.conversation_id
    require_existing = request.require_existing_session
    if require_existing is None:
        require_existing = bool(link_authenticated and session_id)

    def validate_new() -> None:
        _guard_runtime(request.runtime_instance_id)
        if require_existing and session_id:
            read_existing_session(core, session_id, agent_id=request.agent_id)

    async def run() -> dict[str, Any]:
        return await execute(
            request.model_copy(update={"require_existing_session": require_existing})
        )

    try:
        validate_ids(request.session_id, request.conversation_id)
        if require_existing and not session_id:
            raise SessionAdmissionError(422, "session_id_required")
        if request.durable_request:
            if not (
                (request.link_execution or request.external_subscription_execution)
                and request.session_id
                and request.client_message_id
                and request.client_message_id.strip()
            ):
                raise HTTPException(
                    422,
                    "Durable chat requires Link authority, session_id, "
                    "and client_message_id.",
                )
            payload = durable_payload(request)

            async def durable_turn() -> dict[str, Any]:
                if link_authenticated:
                    with child_feed_scope(
                        request.session_id, chat_requests.request_fingerprint(payload)
                    ):
                        return await run()
                return await run()

            return await chat_requests.execute_chat_request(
                lambda: chat_requests.get_chat_request_store(core),
                request.session_id,
                request.client_message_id,
                payload,
                durable_turn,
                validate_new=validate_new,
            )
        if require_existing:
            await asyncio.to_thread(validate_new)
        else:
            _guard_runtime(request.runtime_instance_id)
        return await run()
    except SessionAdmissionError as exc:
        return exc.response()
    except HTTPException as exc:
        # Replaying a persisted failure reconstructs a base HTTPException.
        if exc.status_code == 404 and exc.detail == {"code": "session_not_found"}:
            return JSONResponse(exc.detail, status_code=404)
        raise
