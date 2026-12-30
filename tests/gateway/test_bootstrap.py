"""System prompt, context window ordering and main-session privacy invariants."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from penguin.system.bootstrap import WorkspaceBootstrap, main_session
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import Message, MessageCategory, Session

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def bootstrap(project: Path) -> WorkspaceBootstrap:
    root = project / ".penguin" / "workspace"
    for name, text in {
        "SYSTEM.md": "Be clear",
        "CONTEXT.md": "This checkout",
        "TOOLS.md": "Use uv",
        "MEMORY.md": "PRIVATE",
        "agents/qa.md": "Check the contract",
    }.items():
        (root / name).write_text(text, encoding="utf-8")
    return WorkspaceBootstrap(project)


def test_request_only_prompt_and_epoch_reuse(bootstrap: WorkspaceBootstrap) -> None:
    conversation = ConversationSystem(bootstrap=bootstrap, system_prompt="Base")
    conversation.prepare_conversation("hello")
    before = conversation.session.to_json()
    epoch = ContextEpoch()
    with main_session(conversation.session.id):
        messages = conversation.get_formatted_messages(epoch=epoch)
        assert messages[0] == {"role": "system", "content": "Base"}
        assert "PRIVATE" in messages[1]["content"]
        assert "Be clear" in messages[1]["content"]
        assert "Use uv" in messages[1]["content"]
        assert messages[1]["role"] == "system"
        assert conversation.get_formatted_messages(epoch=epoch) == messages
        assert epoch.generation == 1
    assert "PRIVATE" not in str(conversation.get_formatted_messages(epoch=epoch))
    assert epoch.generation == 2
    assert conversation.session.to_json() == before


def test_persona_and_workspace_changes(bootstrap: WorkspaceBootstrap) -> None:
    conversation = ConversationSystem(bootstrap=bootstrap, agent_id="qa")
    path = bootstrap.directory / "agents" / "qa.md"
    with main_session(conversation.session.id):
        first = str(conversation.get_formatted_messages())
        assert "Persona override for qa" in first and "Check the contract" in first
        assert "PRIVATE" not in first
        path.write_text("Different persona", encoding="utf-8")
        second = str(conversation.get_formatted_messages())
        assert "Different persona" in second and "Check the contract" not in second
        path.unlink()
        assert "Persona override" not in str(conversation.get_formatted_messages())
        assert (bootstrap.directory / "MEMORY.md") not in bootstrap._cache


async def test_memory_never_crosses_request_or_child(
    bootstrap: WorkspaceBootstrap,
) -> None:
    async def run(sid: str, agent: str) -> str:
        with execution_context_scope(ExecutionContext(session_id=sid, agent_id=agent)):
            await asyncio.sleep(0)
            view = bootstrap.prepare(Session(id=sid), "default")
            return str(view.messages)

    with main_session("direct"):
        direct, other, child = await asyncio.gather(
            run("direct", "default"), run("other", "default"), run("direct", "qa")
        )
        assert "PRIVATE" in direct
        assert "PRIVATE" not in other and "PRIVATE" not in child
        assert "Check the contract" in child
    assert "PRIVATE" not in await run("direct", "default")
    with main_session("selected"):
        assert "PRIVATE" not in str(bootstrap.prepare(Session(id="other"), "default"))
    for metadata in [
        {"parent_session_id": "main"},
        {"parentID": "main"},
        {"parent_agent_id": "default"},
        {"agent_id": "qa"},
    ]:
        child = Session(metadata=metadata)
        with main_session(child.id):
            assert "PRIVATE" not in str(bootstrap.prepare(child, "default"))
    for channel in ("webhook", "mcp", "job", "custom"):
        sid = f"gw_{channel}_thread"
        with main_session(sid):
            assert "PRIVATE" not in await run(sid, "default")


def test_foreign_project_and_links_are_ignored(
    bootstrap: WorkspaceBootstrap, tmp_path: Path
) -> None:
    source = Session()
    with execution_context_scope(ExecutionContext(project_root=str(tmp_path))):
        assert bootstrap.prepare(source, "default") is source
    (bootstrap.directory / "secret.md").write_text("do not include")
    assert "do not include" not in str(bootstrap.prepare(source, "../secret"))
    path = bootstrap.directory / "SYSTEM.md"
    path.write_bytes(b"\xff")
    assert "Be clear" not in str(bootstrap.prepare(source, "default"))
    path.write_bytes(b"a" * 33000)
    assert "a" * 200 not in str(bootstrap.prepare(source, "default"))
    path.unlink()
    try:
        path.symlink_to(bootstrap.directory / "MEMORY.md")
    except OSError:
        pytest.skip("Creating symlinks requires local permission")
    assert "PRIVATE" not in str(bootstrap.prepare(source, "default"))


def test_workspace_budget_preserves_adjacent_native_calls(
    bootstrap: WorkspaceBootstrap,
) -> None:
    cwm = ContextWindowManager(token_counter=lambda content: len(str(content)))
    cwm.max_context_window_tokens = 400
    cwm._initialize_token_budgets()
    session = Session(
        messages=[
            Message("user", "old " * 150, MessageCategory.DIALOG),
            Message(
                "assistant",
                "",
                MessageCategory.DIALOG,
                metadata={"tool_calls": [{"id": "call"}]},
            ),
            Message(
                "tool",
                "answer",
                MessageCategory.DIALOG,
                metadata={"tool_call_id": "call"},
            ),
            Message("user", "latest", MessageCategory.DIALOG),
        ]
    )
    selected = ContextEpoch().select(bootstrap.prepare(session, "default"), cwm)
    assert selected.total_tokens <= 400
    assert any("Workspace instructions" in m.content for m in selected.messages)
    assert [m.role for m in selected.messages][-3:] == ["assistant", "tool", "user"]
    assert len(session.messages) == 4
