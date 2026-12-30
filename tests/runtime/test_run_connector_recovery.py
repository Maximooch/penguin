"""Recipient state, live permission and key lifetime are independent of the agent."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from penguin.project import ProjectManager
from penguin.runtime.actions import ActionBlocked
from penguin.runtime.connectors import Capabilities, Receipt, send_with_receipt
from penguin.runtime.execution import execute_attempt
from penguin.tools.runtime import ToolCall, execute_tool_calls_serially

if TYPE_CHECKING:
    from pathlib import Path

BODY = b"private payload"


class Recipient:
    """Offline fake with a real ledger independent of the Run database."""

    def __init__(self, *, applied: bool = False) -> None:
        self.capabilities = Capabilities("billing:acct-A:principal", True, True, 60)
        self.keys: list[str] = []
        self.facts: dict[str, bytes] = {}
        self.permissions: list[bool] = []
        self.allowed = True
        self.applied = applied
        self.lose_retry = False
        self.uncertain = False
        self.invalid = False
        self.hold = asyncio.Event()
        self.hold.set()
        self.entered = asyncio.Event()

    async def authorize(
        self, operation_id: str, payload: bytes, *, write: bool
    ) -> bool:
        self.permissions.append(write)
        return not write or self.allowed

    async def send(self, operation_id: str, payload: bytes) -> Receipt:
        self.keys.append(operation_id)
        if self.applied or len(self.keys) > 1:
            self.facts.setdefault(operation_id, payload)
        if len(self.keys) == 1 or self.lose_retry:
            raise TimeoutError("lost acknowledgement")
        self.entered.set()
        await self.hold.wait()
        return Receipt(
            operation_id,
            hashlib.sha256(payload).hexdigest(),
            "applied",
            "private receipt",
        )

    async def lookup(self, operation_id: str, payload_digest: str) -> Receipt:
        if self.invalid:
            return Receipt("other", payload_digest, "applied", "unrelated")
        if self.uncertain:
            return Receipt(operation_id, payload_digest, "unknown")
        if operation_id in self.facts:
            return Receipt(operation_id, payload_digest, "applied", "private receipt")
        return Receipt(operation_id, payload_digest, "absent")


async def _run(path: Path, recipient: Recipient) -> tuple[ProjectManager, str, str]:
    manager = ProjectManager(path)
    task = manager.create_task("Update", "Once")

    async def execute(_: ToolCall) -> Receipt:
        return await send_with_receipt(recipient, BODY)

    async def work() -> dict[str, str]:
        await execute_tool_calls_serially(
            [ToolCall("request", "update", {}, "responses")], execute
        )
        return {"status": "completed"}

    result = await execute_attempt(manager, task, work)
    assert result["status"] == "interrupted"
    return ProjectManager(path), result["run_id"], recipient.keys[0]


@pytest.mark.parametrize("applied", [True, False])
async def test_recipient_lookup_before_any_keyed_replay(
    tmp_path: Path, applied: bool
) -> None:
    remote = Recipient(applied=applied)
    manager, run, op = await _run(tmp_path, remote)
    assert (
        await manager.runs.reconcile_connector(run, op, remote, BODY, retry=True)
        == "applied"
    )
    assert remote.keys == ([op] if applied else [op, op])
    assert remote.permissions == ([True, False] if applied else [True, False, True])
    assert remote.facts == {op: BODY}
    [action] = manager.runs.actions(run)
    assert not action.review_required and action.resolution == "applied"
    assert manager.runs.get(run).status == "interrupted"
    assert "private" not in repr(manager.runs.events(run))
    with pytest.raises(ValueError):
        await manager.runs.reconcile_connector(run, op, remote, BODY, retry=True)


async def test_permission_loss_expired_window_and_untrusted_payload(
    tmp_path: Path,
) -> None:
    remote = Recipient()
    manager, run, op = await _run(tmp_path, remote)
    reconcile = manager.runs.reconcile_connector
    with pytest.raises(ValueError):
        await reconcile(run, op, remote, b"changed", retry=True)
    caps = remote.capabilities
    remote.capabilities = replace(caps, scope="other")
    with pytest.raises(ValueError):
        await reconcile(run, op, remote, BODY, retry=True)
    remote.capabilities = caps
    remote.invalid = True
    with pytest.raises(ActionBlocked, match="invalid_connector_receipt"):
        await reconcile(run, op, remote, BODY, retry=True)
    remote.invalid = False
    remote.uncertain = True
    assert await reconcile(run, op, remote, BODY, retry=True) == "unknown"
    remote.uncertain = False
    assert await reconcile(run, op, remote, BODY) == "absent"
    remote.allowed = False
    with pytest.raises(PermissionError):
        await reconcile(run, op, remote, BODY, retry=True)
    remote.allowed = True
    with manager.storage._get_connection() as db:
        db.execute("UPDATE action_connectors SET started=started-61")
        db.commit()
    remote.capabilities = replace(caps, retry_seconds=1000)
    with pytest.raises(ActionBlocked, match="retry_unavailable"):
        await reconcile(run, op, remote, BODY, retry=True)
    assert not remote.facts and remote.keys == [op]
    assert manager.runs.actions(run)[0].review_required


async def test_competing_operator_cannot_override_an_inflight_retry(
    tmp_path: Path,
) -> None:
    remote = Recipient()
    manager, run, op = await _run(tmp_path, remote)
    remote.hold.clear()
    reconcile = manager.runs.reconcile_connector
    first = asyncio.create_task(reconcile(run, op, remote, BODY, retry=True))
    await asyncio.wait_for(remote.entered.wait(), 5)
    try:
        with pytest.raises(ActionBlocked, match="in_flight"):
            await reconcile(run, op, remote, BODY, retry=True)
        with pytest.raises(ValueError, match="in progress"):
            manager.runs.resolve_action(run, op, "not_applied", proof="stale")
    finally:
        remote.hold.set()
        assert await first == "applied"
    assert remote.keys == [op, op] and len(remote.facts) == 1


async def test_lost_retry_ack_can_only_be_looked_up(tmp_path: Path) -> None:
    remote = Recipient()
    remote.lose_retry = True
    manager, run, op = await _run(tmp_path, remote)
    reconcile = manager.runs.reconcile_connector
    with pytest.raises(TimeoutError):
        await reconcile(run, op, remote, BODY, retry=True)
    assert manager.runs.actions(run)[0].review_required
    saved = remote.facts.pop(op)
    with pytest.raises(ActionBlocked, match="retry_unavailable"):
        await reconcile(run, op, remote, BODY, retry=True)
    remote.facts[op] = saved
    assert await reconcile(run, op, remote, BODY, retry=True) == "applied"
    assert remote.keys == [op, op]
