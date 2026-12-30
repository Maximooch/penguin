"""Exercise local operator approval and failure-atomic checkpoint replacement."""

from __future__ import annotations

import asyncio
import gzip
import json
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from penguin.core_runtime.process_lifecycle import get_session_request_gate
from penguin.integrations.mcp.server import (
    PenguinMCPServer,
    PenguinMCPServerConfig,
    build_penguin_mcp_server,
)
from penguin.system.checkpoint_manager import CheckpointManager, CheckpointType
from penguin.system.checkpoint_restore import TranscriptRestore
from penguin.system.conversation import ConversationSystem
from penguin.system.session_manager import SessionManager
from penguin.system.state import Message, MessageCategory, Session

if TYPE_CHECKING:
    from pathlib import Path

memory = pytest.importorskip("mcp.shared.memory")
types = pytest.importorskip("mcp.types")
_NAME = "penguin_checkpoint_restore"


@pytest_asyncio.fixture
async def runtime(tmp_path: Path) -> SimpleNamespace:
    store = SessionManager(str(tmp_path / "sessions"), auto_save_interval=0)
    checkpoints = CheckpointManager(tmp_path, store)
    active = store.create_session()
    active.add_message(Message("user", "private first message", MessageCategory.DIALOG))
    key = await checkpoints.create_checkpoint(
        active, active.messages[-1], CheckpointType.MANUAL
    )
    active.add_message(Message("assistant", "private reply", MessageCategory.DIALOG))
    active.metadata["approval"] = "current"
    active.add_tool_call_record({"call_id": "kept"})
    assert store.save_session(active)
    conversation = ConversationSystem(
        session_manager=store, checkpoint_manager=checkpoints
    )
    manager = SimpleNamespace(
        current_agent_id="default",
        agent_sessions={"default": conversation},
        conversation=conversation,
        session_manager=store,
        checkpoint_manager=checkpoints,
    )
    tools = SimpleNamespace(
        get_tools=lambda: [{"name": _NAME}],
        get_local_tools=lambda: [{"name": _NAME}],
        execute_tool=Mock(side_effect=AssertionError("spoofed ToolManager entry")),
    )
    core = SimpleNamespace(conversation_manager=manager)
    server = build_penguin_mcp_server(
        tools,
        core=core,
        checkpoint_restore_session=active.id,
        allow_tools=[_NAME],
        expose_resources=False,
        expose_prompts=False,
    )
    return SimpleNamespace(
        core=core,
        manager=manager,
        server=server,
        active=active,
        store=store,
        checkpoints=checkpoints,
        key=key,
        initial=active.to_json(),
        args={"session_id": active.id, "checkpoint_id": key},
        primary=store.base_path / f"{active.id}.json",
        path=checkpoints.checkpoints_path / f"{key}.json.gz",
    )


async def _call(client: Any, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    result = await asyncio.wait_for(client.call_tool(_NAME, {**args, **kwargs}), 8)
    assert not result.isError, result
    return json.loads(result.content[0].text)


def _unchanged(h: SimpleNamespace) -> None:
    assert h.store.current_session is h.active
    assert h.manager.conversation.session is h.active
    assert h.active.to_json() == h.initial
    assert h.primary.read_text(encoding="utf-8") == h.initial


async def _accept(_context: Any, _params: Any) -> Any:
    return types.ElicitResult(action="accept", content={"confirmed": True})


@pytest.mark.asyncio
async def test_interactive_backup_can_itself_be_restored(
    runtime: SimpleNamespace,
) -> None:
    h = runtime
    approvals = []

    async def confirm(context: Any, params: Any) -> Any:
        approvals.append(params.message)
        return await _accept(context, params)

    async with memory.create_connected_server_and_client_session(
        h.server.create_fastmcp(), elicitation_callback=confirm
    ) as client:
        (tool,) = (await client.list_tools()).tools
        assert set(tool.inputSchema["properties"]) == {
            "session_id",
            "checkpoint_id",
            "dry_run",
        }
        preview = await _call(client, h.args)
        assert preview == {
            **h.args,
            "dry_run": True,
            "current_messages": 2,
            "restored_messages": 1,
        }
        _unchanged(h)
        assert not approvals
        result = await _call(client, h.args, dry_run=False)
        assert len(approvals) == 1
        assert h.key in approvals[0] and h.active.id in approvals[0]
        assert "private" not in approvals[0] + json.dumps(result)
        replacement = h.store.current_session
        assert replacement is h.manager.conversation.session
        assert replacement.id == h.active.id
        assert replacement.metadata["approval"] == "current"
        assert replacement.tool_call_records == [{"call_id": "kept"}]
        assert replacement.messages == h.active.messages[:1]
        assert Session.from_json(h.primary.read_text(encoding="utf-8")) == replacement
        assert not h.store.save_session(h.active)
        undo = result["backup_checkpoint_id"]
        assert h.checkpoints.checkpoint_index[undo].type is CheckpointType.ROLLBACK
        restored = await _call(client, h.args, checkpoint_id=undo, dry_run=False)
        assert len(approvals) == 2
        assert restored["restored_messages"] == 2
        assert h.store.current_session.messages == h.active.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["cancel", "decline", "negative", "missing"])
async def test_model_confirmation_cannot_substitute_for_the_host(
    runtime: SimpleNamespace, decision: str
) -> None:
    h = runtime

    async def confirm(_context: Any, _params: Any) -> Any:
        if decision == "negative":
            return types.ElicitResult(action="accept", content={"confirmed": False})
        return types.ElicitResult(action=decision)

    async with memory.create_connected_server_and_client_session(
        h.server.create_fastmcp(),
        elicitation_callback=None if decision == "missing" else confirm,
    ) as client:
        attempted = await client.call_tool(
            _NAME, {**h.args, "dry_run": False, "confirmed": True}
        )
        assert attempted.isError or "error" in json.loads(attempted.content[0].text)
        denied = await _call(client, h.args, dry_run=False)
        assert denied["error"] in ("approval_declined", "approval_unavailable")
    _unchanged(h)
    assert len(h.checkpoints.checkpoint_index) == 1


def test_disabled_nonstdio_and_spoofed_registrations_cannot_restore(
    runtime: SimpleNamespace,
) -> None:
    h = runtime
    for options in (
        {},
        {"expose_session_tools": False, "checkpoint_restore_session": h.active.id},
        {"transport": "streamable-http", "checkpoint_restore_session": h.active.id},
        {"deny_patterns": (_NAME,), "checkpoint_restore_session": h.active.id},
    ):
        server = PenguinMCPServer(
            h.server.tool_manager,
            PenguinMCPServerConfig(allow_tools=(_NAME,), **options),
            h.core,
        )
        assert server.list_exposed_tools() == []
        assert (
            json.loads(server.call_tool(_NAME, h.args))["error"] == "tool_not_exposed"
        )
    attempted = h.server.call_tool(_NAME, {**h.args, "confirmed": True})
    assert json.loads(attempted)["error"] == "native_stdio_context_required"
    h.server.tool_manager.execute_tool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "risk", ["wrong_session", "unsafe_id", "foreign", "truncated", "busy"]
)
async def test_rejects_mismatched_or_damaged_snapshots_before_approval(
    runtime: SimpleNamespace, risk: str
) -> None:
    h = runtime
    args = dict(h.args)
    if risk == "wrong_session":
        args["session_id"] = "other"
    elif risk == "unsafe_id":
        args["checkpoint_id"] = "../" + h.key
    elif risk == "foreign":
        snapshot = json.loads(gzip.decompress(h.path.read_bytes()))
        snapshot["session"]["metadata"]["branched_from"] = "other"
        h.path.write_bytes(gzip.compress(json.dumps(snapshot).encode()))
    elif risk == "truncated":
        h.path.write_bytes(b"garbage")
    else:
        await get_session_request_gate(h.core, h.active.id).acquire()
    confirm = AsyncMock(side_effect=_accept)
    async with memory.create_connected_server_and_client_session(
        h.server.create_fastmcp(), elicitation_callback=confirm
    ) as client:
        result = await _call(client, args, dry_run=False)
        assert result["error"] in (
            "session_busy",
            "checkpoint_unavailable",
            "session_unavailable",
        )
    confirm.assert_not_awaited()
    _unchanged(h)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["session", "checkpoint", "peer"])
async def test_never_applies_an_approval_to_a_changed_snapshot(
    runtime: SimpleNamespace, changed: str
) -> None:
    h = runtime

    async def confirm(context: Any, params: Any) -> Any:
        assert not get_session_request_gate(h.core, h.active.id).locked()
        if changed == "session":
            h.active.metadata["revision"] = 2
            assert h.store.save_session(h.active)
        elif changed == "peer":
            peer = SessionManager(str(h.store.base_path), auto_save_interval=0)
            current = peer.load_session(h.active.id)
            current.metadata["revision"] = 2
            assert peer.save_session(current)
        else:
            snapshot = json.loads(gzip.decompress(h.path.read_bytes()))
            snapshot["session"]["messages"][0]["content"] = "another target"
            h.path.write_bytes(gzip.compress(json.dumps(snapshot).encode()))
        return await _accept(context, params)

    async with memory.create_connected_server_and_client_session(
        h.server.create_fastmcp(), elicitation_callback=confirm
    ) as client:
        assert (await _call(client, h.args, dry_run=False))[
            "error"
        ] == "session_changed"
    assert h.store.current_session is h.active
    persisted = Session.from_json(h.primary.read_text(encoding="utf-8"))
    assert persisted.messages == h.active.messages
    assert changed == "checkpoint" or persisted.metadata["revision"] == 2
    assert len(h.checkpoints.checkpoint_index) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["backup", "index", "wrong_backup", "save", "compensation"]
)
async def test_publication_requires_verified_backup_and_reports_recovery(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    h = runtime
    if failure == "backup":
        monkeypatch.setattr(
            h.checkpoints, "create_checkpoint", AsyncMock(return_value=None)
        )
    elif failure == "index":
        monkeypatch.setattr(h.checkpoints, "_save_checkpoint_index", lambda: None)
    elif failure == "wrong_backup":
        monkeypatch.setattr(
            h.checkpoints, "create_checkpoint", AsyncMock(return_value=h.key)
        )
    else:
        monkeypatch.setattr(h.store, "_save_index", lambda _value: False)
        if failure == "compensation":
            monkeypatch.setattr(
                "penguin.system.checkpoint_restore.atomic_write_text",
                Mock(side_effect=OSError("storage unavailable")),
            )
    async with memory.create_connected_server_and_client_session(
        h.server.create_fastmcp(), elicitation_callback=_accept
    ) as client:
        result = await _call(client, h.args, dry_run=False)
    if failure in ("save", "compensation"):
        assert result["error"] == (
            "recovery_required" if failure == "compensation" else "restore_failed"
        )
        backup = result["backup_checkpoint_id"]
        assert h.checkpoints.checkpoint_index[backup].type is CheckpointType.ROLLBACK
        assert (
            await h.checkpoints._load_checkpoint_session(backup)
        ).to_json() == h.initial
    else:
        assert result["error"] == "backup_failed"
    if failure != "compensation":
        _unchanged(h)
        return
    # The initial primary write reached disk. A fresh operator can recover
    # the full original messages from the reported durable checkpoint.
    reopened = SessionManager(str(h.store.base_path), auto_save_interval=0)
    current = reopened.load_session(h.active.id, require_existing_session=True)
    assert current and len(current.messages) == 1
    checkpoints = CheckpointManager(h.checkpoints.workspace_path, reopened)
    conversation = ConversationSystem(
        session_manager=reopened, checkpoint_manager=checkpoints
    )
    h.manager.session_manager = reopened
    h.manager.checkpoint_manager = checkpoints
    h.manager.conversation = h.manager.agent_sessions["default"] = conversation
    async with memory.create_connected_server_and_client_session(
        h.server.create_fastmcp(), elicitation_callback=_accept
    ) as client:
        restored = await _call(client, h.args, checkpoint_id=backup, dry_run=False)
    assert restored["restored_messages"] == 2
    assert reopened.current_session.messages == h.active.messages


@pytest.mark.asyncio
async def test_cancellation_while_creating_undo_leaves_no_published_change(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = runtime
    started = asyncio.Event()

    async def stall(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(h.checkpoints, "create_checkpoint", stall)
    plan = TranscriptRestore.prepare(h.manager, h.active.id, h.key)
    task = asyncio.create_task(plan.apply(h.manager))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _unchanged(h)


@pytest.mark.parametrize(
    "flags",
    [
        ["../other"],
        ["local", "--minimal-core"],
        ["local", "--no-session-tools"],
        ["one", "--allow-runtime-tools", "--workflow-session", "two"],
    ],
)
def test_cli_requires_one_explicit_local_session(
    monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    from scripts import penguin_mcp_server as cli

    monkeypatch.setattr(sys, "argv", ["server", "--allow-checkpoint-restore", *flags])
    with pytest.raises(SystemExit):
        cli.parse_args()
