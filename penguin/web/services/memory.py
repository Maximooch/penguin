"""Workspace and caller authorization for the local memory endpoints."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from penguin.memory.access import MemoryScope, memory_tool_allowed
from penguin.tools.memory_tools import search

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["get_memory", "memory_stats", "search_memory", "store_memory"]

logger = logging.getLogger(__name__)


@contextmanager
def _operation() -> Iterator[None]:
    try:
        yield
    except HTTPException:
        raise
    except PermissionError:
        raise HTTPException(403, "Memory access denied") from None
    except (TypeError, ValueError):
        raise HTTPException(422, "Invalid memory request") from None
    except Exception as exc:
        logger.error("Memory operation failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Memory system is unavailable") from None


def _scope(manager: Any) -> MemoryScope:
    if not memory_tool_allowed(manager, "memory_search"):
        raise HTTPException(503, "Memory system is unavailable")
    return MemoryScope.capture(manager)


async def _provider(manager: Any) -> Any:
    provider = await manager.ensure_memory_provider()
    if provider is None:
        raise HTTPException(503, "Memory system is unavailable")
    return provider


async def store_memory(manager: Any, request: Any) -> dict[str, Any]:
    """Bind content to the authenticated scope, independently of caller metadata."""
    with _operation():
        metadata = _scope(manager).bind(request.metadata)
        provider = await _provider(manager)
        memory_id = await provider.add_memory(
            content=request.content, metadata=metadata, categories=request.categories
        )
        return {
            "memory_id": memory_id,
            "status": "success",
            "message": "Memory stored successfully",
        }


async def get_memory(manager: Any, memory_id: str) -> dict[str, Any]:
    """Use the same missing response for absent and non-owned IDs."""
    with _operation():
        scope = _scope(manager)
        provider = await _provider(manager)
        record = scope.visible(await provider.get_memory(memory_id))
        if record is None:
            raise HTTPException(404, "Memory not found")
        return record


async def search_memory(manager: Any, request: Any) -> dict[str, Any]:
    """Count only visible records, including an empty list for no matches."""
    with _operation():
        _scope(manager)
        records = await search(
            manager,
            request.query,
            k=5 if request.max_results is None else request.max_results,
            memory_type=request.memory_type,
            categories=request.categories,
        )
        return {"query": request.query, "results": records, "count": len(records)}


async def memory_stats(manager: Any) -> dict[str, Any]:
    """Only the local workspace operator may see store-wide statistics."""
    with _operation():
        scope = _scope(manager)
        provider = await _provider(manager)
        if scope.owner or scope.session_id or scope.agent_id != "default":
            return {"status": "ready"}
        return await provider.get_memory_stats()
