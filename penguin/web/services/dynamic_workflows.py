"""Local credential binding, safe HTTP errors and resumable audit progress."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from penguin.orchestration.dynamic.access import WorkflowUnavailable
from penguin.orchestration.dynamic.schema import WorkflowError
from penguin.orchestration.dynamic.service import workflows_for
from penguin.orchestration.dynamic.store import WorkflowNotFound
from penguin.project.exceptions import StorageError
from penguin.security.approval_owner import approval_owner

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from fastapi import Request

    from penguin.orchestration.dynamic.service import DynamicWorkflowService

__all__ = ["access", "cursor", "events", "signal", "status"]

logger = logging.getLogger(__name__)
_LOCAL = frozenset({"api_key", "startup_token", "session", "jwt"})


@contextmanager
def access(request: Request, core: Any) -> Iterator[tuple[DynamicWorkflowService, str]]:
    """Bind every command to the locally authenticated credential, never the body."""
    actor = approval_owner()
    state = getattr(request, "state", None)
    if (
        not actor
        or getattr(state, "authenticated", False) is not True
        or getattr(state, "auth_method", None) not in _LOCAL
    ):
        raise HTTPException(403, "A local workflow credential is required")
    try:
        yield workflows_for(core), actor
    except WorkflowNotFound as error:
        raise HTTPException(404, "Workflow not found") from error
    except WorkflowUnavailable as error:
        raise HTTPException(503, str(error)) from error
    except WorkflowError as error:
        raise HTTPException(409, str(error)) from error
    except StorageError as error:
        raise HTTPException(503, "Workflow storage unavailable") from error


async def status(request: Request, core: Any, workflow_id: str) -> dict[str, Any]:
    """Preserve legacy workflow routing while serving owned dynamic IDs."""
    with access(request, core) as (service, actor):
        state = await service.get(workflow_id, actor)
        return state.public()


async def signal(
    request: Request,
    core: Any,
    workflow_id: str,
    name: str,
    payload: dict[str, Any] | None,
) -> dict[str, Any]:
    """Validate dynamic signal fields before applying an operator decision."""
    data = payload or {}
    if set(data) - {"feedback", "plan_digest"}:
        raise HTTPException(422, "Unexpected workflow signal fields")
    with access(request, core) as (service, actor):
        state = await service.signal(
            workflow_id,
            actor,
            name.lower(),
            feedback=data.get("feedback"),
            digest=data.get("plan_digest"),
        )
        return {"signal": name.lower(), **state.public()}


def cursor(request: Request, after: int) -> int:
    """Use an EventSource reconnect cursor without accepting invalid SQL integers."""
    prior = request.headers.get("last-event-id")
    if prior is None:
        return after
    if (
        not prior.isascii()
        or not prior.isdecimal()
        or len(prior) > 19
        or int(prior) >= 2**63
    ):
        raise HTTPException(422, "Invalid workflow event cursor")
    return max(after, int(prior))


async def events(
    service: DynamicWorkflowService, workflow_id: str, actor: str, after: int
) -> AsyncIterator[str]:
    """Replay only owner-scoped committed facts, including the last terminal write."""
    store = service.store
    idle = 0
    try:
        while True:
            page = await asyncio.to_thread(store.events, workflow_id, actor, after)
            if page:
                idle = 0
                for item in page:
                    after = item["sequence"]
                    yield (
                        f"id: {after}\nevent: {item['type']}\n"
                        f"data: {json.dumps(item, separators=(',', ':'))}\n\n"
                    )
                continue
            if not await asyncio.to_thread(store.has_owner, workflow_id, actor):
                # Recheck after observing a quiescent state. The final write
                # may have raced the empty page above.
                if not await asyncio.to_thread(store.events, workflow_id, actor, after):
                    return
                continue
            idle += 1
            if idle % 40 == 0:
                yield ": workflow active\n\n"
                await service.get(workflow_id, actor)
            await asyncio.sleep(0.25)
    except (StorageError, WorkflowError) as error:
        logger.warning("Workflow event stream closed cause=%s", type(error).__name__)
