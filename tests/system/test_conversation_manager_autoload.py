"""Contract tests for bounded document selection at the user-turn boundary."""

from __future__ import annotations

import asyncio
import os
from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
import yaml
from pydantic import ValidationError

from penguin.config_context import ContextPolicy
from penguin.config_security import project_settings
from penguin.llm.model_config import ModelConfig
from penguin.security.permission_engine import PermissionResult
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_loader import ContextFiles
from penguin.system.context_packet import (
    ContextPacket,
    build_context_packet,
    prepare_context_packet,
)
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.conversation_manager import ConversationManager
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import MessageCategory

if TYPE_CHECKING:
    from pathlib import Path


def _model() -> ModelConfig:
    return ModelConfig(
        model="test", provider="openrouter", max_context_window_tokens=100_000
    )


def _conversation(root: Path, **settings: Any) -> ConversationSystem:
    window = ContextWindowManager(
        model_config=_model(),
        policy=ContextPolicy(target_prompt_tokens=8000, **settings),
        token_counter=len,
    )
    conversation = ConversationSystem(context_window_manager=window)
    conversation.context_files = ContextFiles(root, root)
    return conversation


def _write(root: Path, **files: str) -> None:
    folder = root / "context"
    folder.mkdir(exist_ok=True)
    (folder / "context_config.yml").write_text(
        yaml.safe_dump({"core_files": list(files)}), encoding="utf-8"
    )
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")


def _options() -> dict[str, Any]:
    return dict(
        api_client=SimpleNamespace(system_prompt=""),
        model_config=_model(),
        tool_kwargs={},
        apply_notice=lambda rows: rows,
    )


def _packet(
    conversation: ConversationSystem, epoch: ContextEpoch | None = None
) -> ContextPacket:
    return build_context_packet(conversation, epoch=epoch, **_options())


@pytest.mark.parametrize("enabled", [False, True])
def test_autoload_is_per_turn_and_never_written_to_the_session(
    tmp_path: Path, enabled: bool
) -> None:
    (tmp_path / "PENGUIN.md").write_text("Project rules", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Lower priority", encoding="utf-8")
    manager = ConversationManager(
        workspace_path=tmp_path,
        model_config=_model(),
        auto_save_interval=0,
        context_policy=ContextPolicy(autoload_project_docs=enabled),
        skills_config={"skills": {"enabled": False}},
    )
    try:
        conversation = manager.conversation
        assert "Project rules" not in repr(conversation.session)
        conversation.prepare_conversation("hello")
        before = deepcopy(conversation.session)
        packet = _packet(conversation)
        assert ("Project rules" in repr(packet.messages)) == enabled
        assert "Lower priority" not in repr(packet.messages)
        assert conversation.session == before
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_selective_snippets_use_latest_user_and_freeze_until_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path,
        **{
            "book.md": "unrelated " * 10000 + "\n# Index\nquartz shard location",
            "rest.md": "old coffee recipe",
        },
    )
    conversation = _conversation(tmp_path)
    conversation.prepare_conversation("coffee")
    conversation.add_assistant_message("ok")
    conversation.prepare_conversation("Where is the quartz shard?")
    reads = []
    read = ContextFiles.references

    def count(source: ContextFiles, **kwargs: Any) -> Any:
        reads.append(source.workspace)
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return read(source, **kwargs)

    monkeypatch.setattr(ContextFiles, "references", count)
    epoch = ContextEpoch()
    first = await prepare_context_packet(conversation, epoch=epoch, **_options())
    assert "book.md#L" in first.messages[0]["content"]
    assert "quartz shard location" in first.messages[0]["content"]
    assert "recipe" not in repr(first.messages)
    assert first.window and first.window.get_usage(MessageCategory.CONTEXT) <= 800
    assert first.window.get_token_usage()["total"] <= 8000
    (tmp_path / "context" / "book.md").write_text("quartz updated", encoding="utf-8")
    conversation.add_message("system", "coffee", MessageCategory.SYSTEM_OUTPUT)
    second = await prepare_context_packet(conversation, epoch=epoch, **_options())
    assert second.messages[: len(first.messages)] == first.messages
    assert epoch.generation == 1
    assert reads == [tmp_path]
    conversation.prepare_conversation("quartz")
    third = await prepare_context_packet(conversation, **_options())
    assert "quartz updated" in third.messages[0]["content"]
    assert reads == [tmp_path, tmp_path]
    assert "quartz updated" not in repr(conversation.session.messages)


def test_manual_attachment_outranks_automatic_context_with_no_duplicate(
    tmp_path: Path,
) -> None:
    _write(tmp_path, **{"manual.md": "manual attachment", "other.md": "quartz " * 500})
    conversation = _conversation(tmp_path, project_context={"max_tokens": 160})
    assert conversation.load_context_file("context/manual.md")
    conversation.prepare_conversation("manual quartz")
    packet = _packet(conversation)
    text = repr(packet.messages)
    assert text.count("manual attachment") == 1
    assert "other.md#L" in text
    assert packet.window
    assert packet.window.get_usage(MessageCategory.CONTEXT) <= 160 + 96
    # Existing explicit references may consume the entire category allowance.
    conversation.add_context("fixed" * 350, source="deliberate")
    constrained = _packet(conversation)
    assert "manual attachment" in repr(constrained.messages)
    assert "deliberate" in repr(constrained.messages)
    assert (
        constrained.window
        and constrained.window.get_usage(MessageCategory.CONTEXT) <= 2000
    )


def test_eager_opt_out_and_policy_validation(tmp_path: Path) -> None:
    _write(tmp_path, **{"book.md": "carrot cake"})
    for strategy in ("off", "selective", "eager"):
        conversation = _conversation(tmp_path, project_context={"retrieval": strategy})
        conversation.prepare_conversation("quartz")
        assert ("carrot cake" in repr(_packet(conversation).messages)) == (
            strategy == "eager"
        )
        assert conversation.load_context_file("book.md")
        assert repr(_packet(conversation).messages).count("carrot cake") == 1
    for value in ({"retrieval": "unknown"}, {"max_tokens": -1}, {"autoload_budget": 2}):
        with pytest.raises(ValidationError):
            ContextPolicy(project_context=value)
    for value in ({"retrieval": "eager"}, {"max_tokens": 80000}):
        request = {
            "context": {
                "project_context": value,
                "load_from_project": True,
                "autoload_project_docs": True,
            }
        }
        assert not project_settings(request, {}).get("context")
    assert project_settings({"context": {"project_context": {"retrieval": "off"}}}, {})[
        "context"
    ]["project_context"] == {"retrieval": "off"}


def test_attachments_stay_within_roots_and_obey_current_policy(tmp_path: Path) -> None:
    workspace, project = tmp_path / "workspace", tmp_path / "project"
    workspace.mkdir()
    project.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    _write(workspace, **{"book.md": "inside"})
    script = project / "main.py"
    script.write_text("print(1)", encoding="utf-8")
    forbidden = project / ".env.md"
    forbidden.write_text("secret", encoding="utf-8")
    source = ContextFiles(workspace, project)
    assert source.attachment("book.md").text == "inside"
    assert source.attachment(str(script)).source == "main.py"
    assert source.attachment(str(outside)) is None
    assert source.attachment("../outside.md") is None
    assert source.attachment("context/../../outside.md") is None
    assert source.attachment(".env.md") is None
    assert source.attachment("context_config.yml") is None
    assert source.attachment("main.py:stream.txt") is None
    assert source.attachment(".hidden/notes.md") is None
    assert source.attachment("conversations/private.md") is None
    assert source.attachment("book.md\x00") is None
    assert [row["path"] for row in source.available()] == ["context/book.md"]
    with execution_context_scope(ExecutionContext(allowed_roots=(str(project),))):
        assert source.attachment("book.md") is None
        assert source.attachment("main.py")
    with execution_context_scope(ExecutionContext(allowed_roots=())):
        assert not source.available()
        assert source.attachment(str(script)) is None

    allowed = Mock(return_value=(PermissionResult.ASK, "needs approval"))
    manager = ConversationManager.__new__(ConversationManager)
    manager.current_agent_id = "default"
    manager.core = SimpleNamespace(
        tool_manager=SimpleNamespace(check_tool_permission=allowed)
    )
    checked = ContextFiles(workspace, project, authorize=manager._allow_context_read)
    assert checked.attachment("main.py") is None
    allowed.return_value = (PermissionResult.ALLOW, "")
    assert checked.attachment("main.py")
    allowed.return_value = (PermissionResult.DENY, "")
    assert checked.attachment("main.py") is None
    assert not checked.available()


def test_config_traversal_links_binary_and_size_limits(tmp_path: Path) -> None:
    _write(
        tmp_path,
        **{"safe.md": "safe", "large.md": "x" * 300000, "binary.md": "bad\x00data"},
    )
    root = tmp_path / "context"
    (tmp_path / "secret.md").write_text("secret", encoding="utf-8")
    os.link(tmp_path / "secret.md", root / "linked.md")
    config = [
        "safe.md",
        "linked.md",
        "large.md",
        "binary.md",
        "../secret.md",
        str(tmp_path / "secret.md"),
        "safe.md",
        "context_config.yml",
        10,
    ]
    (root / "context_config.yml").write_text(
        yaml.safe_dump({"core_files": config}), encoding="utf-8"
    )
    source = ContextFiles(tmp_path)
    documents = list(source.references(instructions=False))
    assert [row.source for row in documents] == ["context/safe.md"]
    assert source.attachment("linked.md") is None
    (root / "context_config.yml").write_text("- malformed", encoding="utf-8")
    assert not source.configured()


def test_directory_link_cannot_redirect_context(tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "note.md").write_text("secret", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(tmp_path / "outside"), str(workspace / "context"))
    else:
        (workspace / "context").symlink_to(
            tmp_path / "outside", target_is_directory=True
        )
    source = ContextFiles(workspace)
    assert source.attachment("note.md") is None
    assert not source.available()
