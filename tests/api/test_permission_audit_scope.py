"""The web audit points at the current principal, independent of agent ID."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.core_runtime.isolation import RuntimeServices
from penguin.security.approval_owner import approval_owner, approval_owner_scope
from penguin.security.audit import PermissionAuditLogger, configure_audit_logger
from penguin.web import routes
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_credential_scoped_rows_stats_and_operator_export(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "synthetic-A,synthetic-B")
    monkeypatch.setenv("PENGUIN_JWT_SECRET", "s" * 48)
    first = {"X-API-Key": "synthetic-A"}
    other = {"X-API-Key": "synthetic-B"}
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    app.include_router(routes.router)
    endpoint = "/api/v1/security/audit"
    principals: set[str] = set()

    @app.post("/synthetic/{label}")
    async def check(label: str) -> None:
        owner = approval_owner()
        assert owner
        principals.add(owner)
        await asyncio.to_thread(
            audit.log,
            operation="filesystem.read",
            resource=label,
            result="ask",
            reason="review",
            agent_id="worker",
            session_id="shared",
            context={"label": label},
        )

    path = tmp_path / "audit.log"
    with RuntimeServices().activate():
        audit = configure_audit_logger(log_file=str(path), include_context=True)
        audit.log("filesystem.read", "local", "allow", "workspace")
        with TestClient(app, base_url="https://testserver") as client:
            client.post("/synthetic/one", headers=first).raise_for_status()
            client.post("/synthetic/two", headers=other).raise_for_status()
            client.post("/synthetic/three", headers=other).raise_for_status()
            params = {"agent_id": "worker", "category": "filesystem", "limit": 1}
            rows = client.get(endpoint, params=params, headers=first).json()
            assert rows["total"] == 1
            assert rows["entries"][0]["resource"] == "one"
            assert rows["entries"][0]["context"] == {"label": "one"}
            assert "owner" not in rows["entries"][0]
            other_rows = client.get(endpoint, headers=other).json()["entries"]
            assert [row["resource"] for row in other_rows] == ["three", "two"]
            for headers, count in ((first, 1), (other, 2)):
                stats = client.get(f"{endpoint}/stats", headers=headers).json()
                assert stats["total"] == stats["by_result"]["ask"] == count
                assert stats["by_category"]["filesystem"]["total"] == count
        assert audit.get_stats()["total"] == 4
        assert len(audit.get_recent_entries()) == 4
        assert audit.get_stats(caller_only=True)["total"] == 1
        assert audit.get_recent_entries(caller_only=True)[0].resource == "local"

    exported = path.read_text(encoding="utf-8")
    assert len(exported.splitlines()) == 4
    assert len(principals) == 2
    for secret in (*principals, *first.values(), *other.values()):
        assert secret not in exported


def test_inactive_counter_eviction_and_clear_never_return_global_totals(
    tmp_path: Path,
) -> None:
    audit = PermissionAuditLogger(
        max_memory_entries=2,
        log_file=str(tmp_path / "audit.log"),
    )
    for principal in ("one", "two", "one", "three"):
        with approval_owner_scope(principal):
            # Disabled categories still count as checks for their own caller.
            assert audit.log("memory.read", "private", "allow", "review") is None

    assert audit.get_stats()["total"] == 4
    for principal, expected in (("one", 2), ("two", 0), ("three", 1), (None, 0)):
        with approval_owner_scope(principal):
            stats = audit.get_stats(caller_only=True)
            assert stats["total"] == expected
            stats["by_category"].clear()
            assert bool(audit.get_stats(caller_only=True)["by_category"]) == bool(
                expected
            )
            assert audit.get_recent_entries(caller_only=True) == []
    audit.clear()
    with approval_owner_scope("one"):
        assert audit.get_stats(caller_only=True)["total"] == 0
        assert audit.get_stats()["total"] == 0
