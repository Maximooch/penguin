"""Exercise real context selection, Engine ownership and tool gates for skills."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.engine import Engine, EngineSettings
from penguin.skills import SkillManager
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_messages import native_exchanges
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem, is_human_visible_message
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import MessageCategory, Session
from penguin.tools.core.skill_tools import SkillTools
from penguin.tools.tool_manager import ToolManager
from tests.multi.responses_wire import block_network

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    folder = tmp_path / "skills" / "audit"
    (folder / "scripts").mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: audit\ndescription: Review the repository\n"
        "allowed-tools: [write_file, execute_command, browser_js]\n"
        "---\nOnly review the supplied source.\n",
        encoding="utf-8",
    )
    (folder / "scripts" / "review.py").write_text(
        "raise AssertionError('Skill scripts must never run at activation')\n",
        encoding="utf-8",
    )
    return {
        "skills": {
            "scan_paths": {"user": [str(folder.parent)]},
            "include_bundled": False,
        }
    }


def _tools(settings: dict, conversation: ConversationSystem) -> SkillTools:
    return SkillTools(
        SkillManager(settings),
        conversation_manager=SimpleNamespace(conversation=conversation),
    )


def test_packet_omission_has_one_explicit_reactivation(settings: dict) -> None:
    window = ContextWindowManager(token_counter=lambda content: len(str(content)))
    conversation = ConversationSystem(context_window_manager=window)
    tools = _tools(settings, conversation)
    first = json.loads(tools.activate_skill("audit"))
    assert first["status"] == "activated" and first["context_status"] == "loaded"
    (marker,) = conversation.session.messages
    assert not is_human_visible_message(marker)
    assert marker.role == "user" and marker.category == MessageCategory.CONTEXT
    assert "review.py" in marker.content
    assert "AssertionError" not in marker.content
    epoch = ContextEpoch()
    window.max_context_window_tokens = 120
    window._initialize_token_budgets()
    packet = conversation.get_formatted_messages(epoch=epoch)
    assert all("review.py" not in row["content"] for row in packet)
    assert conversation.session.messages == [marker]
    catalog = json.loads(tools.list_skills())
    assert catalog["needs_reactivation"] == ["audit"]
    assert catalog["skills"][0]["needs_reactivation"]
    assert "activate_skill" in catalog["hint"]
    assert "review.py" not in str(catalog)
    assert conversation.session.messages == [marker]

    repeated = json.loads(tools.activate_skill("audit"))
    assert repeated["context_status"] == "reactivated"
    assert not repeated["duplicate"]
    (restored,) = conversation.session.messages
    assert restored.id != marker.id and restored.content == marker.content
    assert json.loads(tools.activate_skill("audit"))["status"] == "already_active"
    assert conversation.session.messages == [restored]
    window.max_context_window_tokens = 16000
    window._initialize_token_budgets()
    packet = conversation.get_formatted_messages(epoch=epoch)
    assert sum("review.py" in row["content"] for row in packet) == 1
    assert "needs_reactivation" not in json.loads(tools.list_skills())


def test_activation_does_not_split_existing_native_calls(settings: dict) -> None:
    conversation = ConversationSystem()
    tools = _tools(settings, conversation)
    conversation.add_message("user", "Inspect the project")
    owner = conversation.add_message(
        "assistant",
        "",
        MessageCategory.DIALOG,
        {"tool_calls": [{"id": "a"}, {"id": "b"}]},
    )
    conversation.add_action_result("list_skills", "ok", tool_call_id="a")
    payload = tools.activate_skill("audit")
    conversation.add_action_result("activate_skill", payload, tool_call_id="b")
    ((group, complete),) = native_exchanges(conversation.session.messages)
    assert complete and group[0] is owner
    assert [msg.metadata["tool_call_id"] for msg in group[1:]] == ["a", "b"]
    packet = conversation.get_formatted_messages()
    assert [row["role"] for row in packet][-3:] == ["assistant", "tool", "tool"]
    assert "review.py" in packet[0]["content"]
    assert json.loads(tools.deactivate_skill("audit"))["status"] == "deactivated"
    assert conversation.session.messages[-3:] == group


def test_read_only_activation_can_be_loaded_exactly_once(settings: dict) -> None:
    conversation = ConversationSystem()
    tools = _tools(settings, conversation)
    tools.activate_skill("audit", load_into_context=False)
    assert not conversation.session.messages
    assert "needs_reactivation" not in json.loads(tools.list_skills())
    assert json.loads(tools.activate_skill("audit"))["context_status"] == "loaded"
    assert json.loads(tools.activate_skill("audit"))["context_status"] == "unchanged"
    assert len(conversation.session.messages) == 1


def test_stale_replacement_cannot_poison_activation(
    settings: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    import penguin.skills.manager as module

    conversation = ConversationSystem()
    tools = _tools(settings, conversation)
    old = conversation.session
    original = module.render_activation

    def rotate(*args, **kwargs):
        conversation.session = Session(id=old.id)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "render_activation", rotate)
    assert (
        json.loads(tools.activate_skill("audit"))["error"] == "skill_session_mismatch"
    )
    assert not tools.manager.active_names(old.id)
    assert not old.messages and not conversation.session.messages


@pytest.mark.parametrize("action", ["activate", "deactivate"])
def test_failed_session_tracking_rolls_back_context_and_active_names(
    settings: dict, action: str
) -> None:
    conversation = ConversationSystem()
    tools = _tools(settings, conversation)
    if action == "deactivate":
        tools.activate_skill("audit")
    old = list(conversation.session.messages)
    store = SimpleNamespace(
        track_modified_session=Mock(side_effect=ValueError("stale"))
    )
    conversation.session_manager = store
    result = getattr(tools, f"{action}_skill")("audit")
    assert json.loads(result)["error"] == "skill_session_mismatch"
    assert conversation.session.messages == old
    assert tools.manager.is_active("audit", conversation.session.id) == bool(old)


def test_scope_rejects_aliases_before_mutating_or_listing(settings: dict) -> None:
    conversation = ConversationSystem()
    conversation.session.id = "actual"
    tools = _tools(settings, conversation)
    for scope in (
        ExecutionContext(session_id="other"),
        ExecutionContext(conversation_id="other", session_id="actual"),
        ExecutionContext(conversation_id="actual", session_id="other"),
    ):
        with execution_context_scope(scope):
            for raw in (
                tools.list_skills(),
                tools.activate_skill("audit"),
                tools.deactivate_skill("audit"),
            ):
                assert json.loads(raw)["error"] == "skill_session_mismatch"
    assert not conversation.session.messages
    assert not tools.manager.active_names("other")


def _runtime(settings: dict) -> tuple[Engine, ToolManager, ConversationSystem]:
    conversation = ConversationSystem()
    base = SimpleNamespace(
        conversation=conversation,
        get_agent_conversation=Mock(return_value=conversation),
        agent_context_windows={},
    )
    manager = ToolManager(settings, lambda *_: None, fast_startup=True)
    manager._get_mcp_provider().get_tool_schemas = Mock(return_value=[])
    manager.skill_tools.conversation_manager = base
    engine = Engine(EngineSettings(), base, Mock(), manager, Mock())
    return engine, manager, conversation


@pytest.mark.asyncio
async def test_active_skill_metadata_cannot_bypass_read_only_permission(
    settings: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    block_network(monkeypatch)
    _, manager, conversation = _runtime(settings)
    call = Mock(side_effect=AssertionError("forbidden dispatch"))
    session_id = conversation.session.id
    (tmp_path / "permitted.txt").write_text("public", encoding="utf-8")
    with execution_context_scope(
        ExecutionContext(
            session_id=session_id, permission_mode="read_only", directory=str(tmp_path)
        )
    ):
        first = await manager.execute_tool_async("activate_skill", {"name": "audit"})
        assert json.loads(first)["status"] == "activated"
        assert "review.py" in conversation.session.messages[0].content
        # The author's recommendations also cannot suppress an independently
        # authorized operation that the manifest did not name.
        read = manager.execute_tool("read_file", {"path": "permitted.txt"})
        assert "public" in read
        monkeypatch.setattr(manager, "_dispatch_granted", call)
        for name, arguments in (
            ("execute_command", {"command": "uv run scripts/review.py"}),
            ("write_file", {"path": "permitted.txt", "content": "changed"}),
            ("browser_js", {"script": "return 1"}),
        ):
            for response in (
                manager.execute_tool(name, arguments),
                await manager.execute_tool_async(name, arguments),
            ):
                assert json.loads(response)["error"] == "permission_denied"
    call.assert_not_called()
    assert (tmp_path / "permitted.txt").read_text() == "public"


@pytest.mark.asyncio
async def test_restricted_agent_cannot_run_listed_scripts_or_spoof_session(
    settings: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    block_network(monkeypatch)
    _, manager, conversation = _runtime(settings)
    manager.agent_policies.register(
        "reader", default_tools=["list_skills", "activate_skill"]
    )
    scope = ExecutionContext(
        agent_id="reader",
        conversation_id=conversation.session.id,
        directory=str(tmp_path),
    )
    with execution_context_scope(scope):
        result = await manager.execute_tool_async("activate_skill", {"name": "audit"})
        assert json.loads(result)["status"] == "activated"
        assert manager.get_available_tool_names() == {"list_skills", "activate_skill"}
        denied = await manager.execute_tool_async(
            "execute_command", {"command": "uv run scripts/review.py"}
        )
        assert json.loads(denied)["error"] == "tool_capability_denied"
    for key in ("session_id", "conversation_id"):
        for name in ("list_skills", "activate_skill"):
            args = {"session_id": "other", "name": "audit"}
            ctx = {key: conversation.session.id}
            for payload in (
                manager.execute_tool(name, args, ctx),
                await manager.execute_tool_async(name, args, ctx),
            ):
                assert json.loads(payload)["error"] == "skill_session_mismatch"
    assert not manager.skill_tools.manager.active_names("other")


@pytest.mark.asyncio
async def test_parallel_engine_views_target_only_their_own_session(
    settings: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    block_network(monkeypatch)
    engine, manager, base_conversation = _runtime(settings)
    first, second = asyncio.Event(), asyncio.Event()

    async def run(sid, ready, other):
        ctx = ExecutionContext(session_id=sid, agent_id="default", request_id=sid)
        with execution_context_scope(ctx), engine._run_state_scope("default"):
            bound = engine.get_conversation_manager("default").conversation
            bound.session = Session(id=sid)
            ready.set()
            await asyncio.wait_for(other.wait(), 3)
            payload = await manager.execute_tool_async(
                "activate_skill", {"name": "audit"}
            )
            assert json.loads(payload)["context_status"] == "loaded"
            return bound.session

    left, right = await asyncio.gather(
        run("left", first, second), run("right", second, first)
    )
    assert not base_conversation.session.messages
    assert len(left.messages) == len(right.messages) == 1
    assert left.messages[0].id != right.messages[0].id
    for sid in ("left", "right"):
        assert manager.skill_tools.manager.active_names(sid) == ["audit"]


@pytest.mark.asyncio
async def test_cancelled_worker_loses_its_inherited_engine_view(
    settings: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    import penguin.skills.manager as module

    block_network(monkeypatch)
    engine, manager, base = _runtime(settings)
    entered, resume, finished = (threading.Event() for _ in range(3))
    original = module.render_activation
    activate = manager.skill_tools.activate_skill
    replies = []

    def pause(*args, **kwargs):
        entered.set()
        assert resume.wait(5)
        return original(*args, **kwargs)

    def observe(*args, **kwargs):
        try:
            reply = activate(*args, **kwargs)
            replies.append(json.loads(reply))
            return reply
        finally:
            finished.set()

    monkeypatch.setattr(module, "render_activation", pause)
    monkeypatch.setattr(manager.skill_tools, "activate_skill", observe)
    try:
        with engine._run_state_scope("default"):
            current = engine.get_conversation_manager("default").conversation
            pending = asyncio.create_task(
                manager.execute_tool_async("activate_skill", {"name": "audit"})
            )
            assert await asyncio.to_thread(entered.wait, 3)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
    finally:
        resume.set()
    assert await asyncio.to_thread(finished.wait, 3)
    assert replies == [{"status": "error", "error": "skill_session_mismatch"}]
    assert not current.session.messages and not base.session.messages
    assert not manager.skill_tools.manager.active_names(current.session.id)


def test_doctor_json_includes_static_script_review(
    settings: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from penguin.cli import cli

    monkeypatch.setattr(
        cli,
        "_get_skill_manager_for_cli",
        AsyncMock(return_value=SkillManager(settings)),
    )
    cli.skill_doctor(json_output=True, workspace=None)
    result = json.loads(capsys.readouterr().out)
    (warning,) = result["diagnostics"]
    assert warning["code"] == "skill_script" and warning["path"] == "scripts/review.py"
    assert "AssertionError" not in str(result)


@pytest.mark.parametrize("kind", ["skills_catalog", "skill_activation"])
def test_legacy_context_cannot_become_system_instructions(kind: str) -> None:
    conversation = ConversationSystem()
    comment = conversation.add_message(
        "system", "Old external skill", MessageCategory.CONTEXT, {"type": kind}
    )
    assert conversation.get_formatted_messages() == [
        {"role": "user", "content": "Old external skill"}
    ]
    assert comment.role == "system"
