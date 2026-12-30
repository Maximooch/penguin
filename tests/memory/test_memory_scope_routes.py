"""A hostile provider cannot bypass memory ownership at the HTTP surface."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.security.approval_owner import approval_owner_scope
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.web import routes

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

_ROOT = "/api/v1/memory"


class _Provider:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}

    async def add_memory(self, **kwargs: Any) -> str:
        memory_id = str(len(self.records) + 1)
        self.records[memory_id] = {"id": memory_id, **kwargs}
        return memory_id

    async def get_memory(self, memory_id: str) -> dict[str, Any] | None:
        return self.records.get(memory_id)

    async def search_memory(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.records.values())


def test_search_lookup_and_stats_are_scoped_before_serialization(
    tmp_path: Path,
) -> None:
    """A dependency supplies trusted identity independently of request JSON."""
    provider = _Provider()
    manager = SimpleNamespace(
        config={},
        workspace_root=str(tmp_path),
        ensure_memory_provider=AsyncMock(return_value=provider),
    )
    owner, session = "principal-a", "session-one"

    async def get_core() -> AsyncIterator[SimpleNamespace]:
        with (
            approval_owner_scope(owner),
            execution_context_scope(ExecutionContext(conversation_id=session)),
        ):
            yield SimpleNamespace(tool_manager=manager)

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_core] = get_core
    with TestClient(app) as client:
        saved = client.post(
            f"{_ROOT}/store",
            json={"content": "sensitive", "metadata": {"tag": "review"}},
        )
        assert saved.status_code == 200
        memory_id = saved.json()["memory_id"]
        own = client.get(f"{_ROOT}/{memory_id}")
        assert own.json()["metadata"] == {"tag": "review"}
        assert "_penguin_memory_scope" not in own.text
        records = client.post(f"{_ROOT}/search", json={"query": "sensitive"})
        assert records.json()["results"] == [own.json()]
        assert "_penguin_memory_scope" not in records.text
        missing = client.get(f"{_ROOT}/missing")
        assert missing.status_code == 404
        for owner, session in (
            ("principal-b", "session-one"),
            ("principal-a", "session-two"),
            (None, "session-one"),
            ("principal-a", None),
        ):
            denied = client.get(f"{_ROOT}/{memory_id}")
            assert denied.status_code == 404
            assert denied.content == missing.content
            search = client.post(f"{_ROOT}/search", json={"query": "example"})
            assert search.json() == {"query": "example", "count": 0, "results": []}
            assert client.get(f"{_ROOT}/stats").json() == {"status": "ready"}
        forged = client.post(
            f"{_ROOT}/store",
            json={
                "content": "forged",
                "metadata": provider.records[memory_id]["metadata"],
            },
        )
        assert forged.status_code == 403
        assert len(provider.records) == 1
        manager.ensure_memory_provider.side_effect = RuntimeError("private failure")
        failure = client.get(f"{_ROOT}/{memory_id}")
        assert failure.status_code == 503
        assert "private failure" not in failure.text
