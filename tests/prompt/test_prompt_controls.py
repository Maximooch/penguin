"""Durability, authentication and race tests for public session controls."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from penguin.api_client import PenguinClient
from penguin.core import PenguinCore
from penguin.core_runtime.startup import initialize_prompt_and_output_state
from penguin.prompt.controls import (
    PromptConflict,
    PromptMissing,
    PromptSelection,
    PromptSettings,
    PromptUnavailable,
    PromptUpdate,
    prompt_options,
)
from penguin.prompt.request import RequestPrompt
from penguin.security.agent_registry import AgentPolicyRegistry
from penguin.security.approval_owner import approval_owner_scope
from penguin.security.tool_capabilities import ToolCapabilityPolicy
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.runtime_event_ledger import RuntimeEventLedger
from penguin.system.runtime_events import build_runtime_event
from penguin.system.session_manager import SessionManager
from penguin.system.session_paths import session_path
from penguin.system.session_snapshots import StoredSession, locked_copies
from penguin.system.state import Session
from penguin.system_prompt import get_system_prompt

if TYPE_CHECKING:
    from pathlib import Path

_PRIVATE = "sensitive privately configured instruction"
_OWNER = "first-private-authenticated-owner"


def core_at(directory: Path, *, overlay: str = _PRIVATE) -> PenguinCore:
    """Use production prompt, permission, file and ledger code without a provider."""
    store = SessionManager(str(directory / "conversations"), auto_save_interval=0)
    core = PenguinCore.__new__(PenguinCore)
    core.config = SimpleNamespace(output=None)
    core.api_client = SimpleNamespace(set_system_prompt=Mock())
    initialize_prompt_and_output_state(
        core,
        {"prompt": {"personality": {"overlay": overlay}}},
        get_system_prompt=get_system_prompt,
        fallback_system_prompt="fallback",
    )
    core.api_client.system_prompt = core.system_prompt
    core.conversation_manager = SimpleNamespace(
        session_manager=store,
        current_agent_id="default",
        agent_session_managers={"default": store, "child": store},
        conversation=SimpleNamespace(session=None),
    )
    agents = AgentPolicyRegistry(str)
    agents.register("child", permissions={"mode": "read_only"})
    manager = SimpleNamespace(
        agent_policies=agents,
        _permission_enabled=True,
        permission_enforcer=SimpleNamespace(mode="workspace"),
        startup=ToolCapabilityPolicy(None),
    )
    manager.effective_tool_policy = lambda ctx: agents.capabilities(
        ctx["agent_id"], manager.startup, require_registered=True
    )
    core.tool_manager = manager
    core.event_bus = SimpleNamespace(emit=AsyncMock())
    core._runtime_event_ledger_v1 = RuntimeEventLedger(directory / "ledger.sqlite")
    return core


@pytest.fixture
def active(tmp_path: Path) -> tuple[PenguinCore, SessionManager, Session]:
    core = core_at(tmp_path)
    manager = core.conversation_manager
    session = manager.session_manager.create_session()
    manager.conversation.session = session
    assert _PRIVATE in core.system_prompt
    return core, manager.session_manager, session


def change(settings: PromptSettings, **fields: Any) -> PromptUpdate:
    return PromptUpdate(
        expected_revision=settings.revision, changes=PromptSelection(**fields)
    )


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"work_mode": None},
        {"quality_overlays": None},
        {"work_mode": "test"},
        {"work_mode": "direct"},
        {"work_mode": "production"},
        {"quality_overlays": ["product", "product"]},
        {"quality_overlays": "rigorous"},
        {"response_style": "text"},
        {"personality_profile": "inline"},
        {"personality_overlay": _PRIVATE},
        {"capabilities": "full"},
        {"agent_id": "child"},
        {"git_attribution_prompt": False},
        {"tools": ["write_file"]},
    ],
)
def test_unsupported_or_authority_fields_rejected(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PromptSelection.model_validate(fields)


def test_public_options_are_the_renderer_choices() -> None:
    options = prompt_options()
    assert [w.name.value for w in options.work_modes] == [
        "build",
        "plan",
        "review",
        "research",
        "chat",
    ]
    for choice in options.work_modes:
        assert choice.description
        assert PromptSelection(work_mode=choice.name)
    for option in options.quality_overlays:
        assert option.description
        assert PromptSelection(quality_overlays=[option.name])
    for style in options.response_styles:
        assert PromptSelection(response_style=style)
    for profile in options.personality_profiles:
        assert PromptSelection(personality_profile=profile)


def test_update_roundtrips_without_turning_omitted_dimensions_into_null() -> None:
    patch = PromptUpdate(
        expected_revision="b" * 64,
        changes=PromptSelection(quality_overlays=[]),
    )
    assert patch.model_dump(mode="json")["changes"] == {"quality_overlays": []}
    assert PromptUpdate.model_validate_json(patch.model_dump_json()) == patch


@pytest.mark.asyncio
async def test_legacy_setters_preserve_independent_dimensions_and_persist(
    active: tuple[PenguinCore, SessionManager, Session], tmp_path: Path
) -> None:
    core, _, session = active
    old = await core.get_prompt_settings(session.id)
    chosen = await core.update_prompt_settings(
        session.id, change(old, quality_overlays=["product"], response_style="plain")
    )
    core.set_work_mode("plan")
    plan = await core.get_prompt_settings(session.id)
    assert plan.dimensions.work_mode == "plan"
    assert plan.dimensions.quality_overlays == chosen.dimensions.quality_overlays
    assert plan.dimensions.response_style == "plain"
    core.set_output_style("explanatory")
    restored = await core_at(tmp_path).get_prompt_settings(session.id)
    assert restored.dimensions.work_mode == "plan"
    assert restored.dimensions.quality_overlays == ("product",)
    assert restored.dimensions.response_style == "explanatory"
    with pytest.raises(PromptConflict):
        await core.update_prompt_settings(session.id, change(chosen, work_mode="chat"))


@pytest.mark.asyncio
async def test_later_application_client_is_authoritative_over_saved_dimensions(
    active: tuple[PenguinCore, SessionManager, Session],
) -> None:
    core, _, session = active
    old = await core.get_prompt_settings(session.id)
    await core.update_prompt_settings(session.id, change(old, work_mode="plan"))
    core.api_client.system_prompt = "private application policy"
    snapshot = RequestPrompt.capture(core, core.api_client, None, session.id, "default")
    assert snapshot and snapshot.text == core.api_client.system_prompt
    current = await core.get_prompt_settings(session.id)
    assert current.custom
    assert core.api_client.system_prompt not in current.model_dump_json()
    with pytest.raises(PromptConflict):
        await core.update_prompt_settings(session.id, change(current, work_mode="chat"))


@pytest.mark.asyncio
async def test_python_client_roundtrip_restart_and_frozen_request(
    active: tuple[PenguinCore, SessionManager, Session], tmp_path: Path
) -> None:
    core, store, session = active
    client = PenguinClient()
    client._core = core
    client._initialized = True
    assert client.get_prompt_options() == prompt_options()
    sid = session.id
    path = session_path(store.base_path, sid)
    before = path.read_bytes()
    earlier = store.current_session
    with approval_owner_scope(_OWNER):
        old = await client.get_prompt_settings(sid)
        assert old.dimensions.work_mode == "build"
        assert not old.custom
        assert not old.capabilities.mismatch
        captured = RequestPrompt.capture(core, core.api_client, None, sid, "default")
        assert captured and "## Build mode" in captured.text
        new = await client.update_prompt_settings(
            sid,
            change(
                old,
                work_mode="review",
                personality_profile="minimal",
                quality_overlays=["complexity_review", "rigorous"],
                response_style="plain",
            ),
        )
        assert _PRIVATE not in new.model_dump_json()
        assert _OWNER not in new.model_dump_json()
        assert old.fingerprint != new.fingerprint
        assert old.revision != new.revision
        assert new.dimensions.quality_overlays == ("complexity_review", "rigorous")
        assert new.capabilities.recommended == "read_only"
        assert new.capabilities.available == "full" and new.capabilities.mismatch
        refreshed = core_at(tmp_path)
        assert await refreshed.get_prompt_settings(sid) == new
        following = RequestPrompt.capture(
            refreshed, refreshed.api_client, None, sid, "default"
        )
        assert following and "## Review mode" in following.text
        assert _PRIVATE in following.text
        assert "## Review mode" not in captured.text
        assert core.get_rendered_prompt().text == following.text
        assert core.get_work_mode() == "review"
        assert core.get_output_style() == "plain"
        assert new.fingerprint == core.get_rendered_prompt().fingerprint
        assert refreshed.conversation_manager.session_manager.current_session is None
        with approval_owner_scope("another"):
            other = await core.get_prompt_settings(sid)
            assert other.dimensions == old.dimensions and other.revision != old.revision
            with pytest.raises(PromptConflict):
                await core.update_prompt_settings(sid, change(new, work_mode="chat"))
        assert (
            await core.get_prompt_settings(sid, agent_id="child")
        ).dimensions == old.dimensions
    assert store.current_session is earlier
    assert path.read_bytes() == before
    body = session_path(store.base_path, sid, "prompt").read_text(encoding="utf-8")
    assert _PRIVATE not in body and _OWNER not in body
    assert "personality_overlay" not in body
    assert "system_prompt" not in body


@pytest.mark.asyncio
async def test_cas_with_two_independent_stores_and_no_op(
    active: tuple[PenguinCore, SessionManager, Session], tmp_path: Path
) -> None:
    first, _, session = active
    second = core_at(tmp_path)
    old = await first.get_prompt_settings(session.id)
    both = await asyncio.gather(
        first.update_prompt_settings(session.id, change(old, work_mode="chat")),
        second.update_prompt_settings(session.id, change(old, work_mode="plan")),
        return_exceptions=True,
    )
    assert len([r for r in both if isinstance(r, PromptConflict)]) == 1
    (winner,) = [r for r in both if isinstance(r, PromptSettings)]
    assert await first.get_prompt_settings(session.id) == winner
    assert await second.get_prompt_settings(session.id) == winner
    assert (
        await second.update_prompt_settings(
            session.id, change(winner, work_mode=winner.dimensions.work_mode)
        )
        == winner
    )
    again = await first.update_prompt_settings(
        session.id, change(winner, work_mode="build")
    )
    assert again.dimensions == old.dimensions
    assert again.revision != old.revision
    with pytest.raises(PromptConflict):
        await first.update_prompt_settings(session.id, change(old, work_mode="chat"))
    assert first.event_bus.emit.await_count + second.event_bus.emit.await_count == 2


@pytest.mark.asyncio
async def test_session_event_is_content_free_durable_and_once(
    active: tuple[PenguinCore, SessionManager, Session],
) -> None:
    core, _, session = active
    ledger = core._runtime_event_ledger_v1
    marker = build_runtime_event(
        event_type="session.created", payload={"sessionID": session.id}
    )
    assert ledger.append(marker)
    with approval_owner_scope(_OWNER):
        old = await core.get_prompt_settings(session.id)
        new = await core.update_prompt_settings(
            session.id, change(old, work_mode="research")
        )
    (event,) = ledger.replay_after(marker["id"], session_id=session.id).events
    assert event["type"] == "session.prompt.updated"
    assert event["payload"] == {"sessionID": session.id, "agentID": "default"}
    core.event_bus.emit.assert_awaited_once()
    topic, frame = core.event_bus.emit.await_args.args
    assert topic == "opencode_event" and frame["id"] == event["id"]
    for private in (_OWNER, _PRIVATE, new.fingerprint, new.revision, "research"):
        assert private not in json.dumps([frame, event])


@pytest.mark.asyncio
async def test_ledger_failure_rolls_back_updates_even_when_previous_file_exists(
    active: tuple[PenguinCore, SessionManager, Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, store, session = active
    path = session_path(store.base_path, session.id, "prompt")
    old = await core.get_prompt_settings(session.id)
    for existing in (False, True):
        if existing:
            old = await core.update_prompt_settings(
                session.id, change(old, work_mode="research")
            )
        with monkeypatch.context() as patch:
            patch.setattr(
                core._runtime_event_ledger_v1, "append", Mock(return_value=False)
            )
            with pytest.raises(PromptUnavailable):
                await core.update_prompt_settings(
                    session.id, change(old, work_mode="plan")
                )
        assert path.is_file() == existing
        assert await core.get_prompt_settings(session.id) == old
    assert core.event_bus.emit.await_count == 1


@pytest.mark.asyncio
async def test_capability_indicator_never_changes_runtime_permissions(
    active: tuple[PenguinCore, SessionManager, Session],
) -> None:
    core, _, session = active
    sid = session.id
    manager = core.tool_manager
    restricted = await core.get_prompt_settings(sid, agent_id="child")
    assert restricted.capabilities.available == "read_only"
    assert restricted.capabilities.mismatch
    new = await core.update_prompt_settings(
        sid, change(restricted, work_mode="plan"), agent_id="child"
    )
    assert not new.capabilities.mismatch
    manager.startup = ToolCapabilityPolicy(frozenset())
    no_tools = await core.get_prompt_settings(sid, agent_id="child")
    assert no_tools.capabilities.available == "no_tools"
    assert no_tools.capabilities.mismatch
    build = await core.update_prompt_settings(
        sid, change(new, work_mode="build"), agent_id="child"
    )
    assert build.capabilities.available == "no_tools"
    assert manager.agent_policies.get("child").agent_config.mode == "read_only"
    assert manager.startup.allowed_names == frozenset()
    manager.startup = ToolCapabilityPolicy(frozenset({"read_file"}))
    default = await core.get_prompt_settings(sid)
    assert default.capabilities.available == "read_only"
    assert default.capabilities.mismatch


@pytest.mark.asyncio
async def test_invalid_session_and_cross_scope_reads_never_activate_or_create(
    active: tuple[PenguinCore, SessionManager, Session],
) -> None:
    core, store, session = active
    before = set(store.base_path.iterdir())
    for sid, agent in (
        ("missing", "default"),
        ("../other", "default"),
        (session.id, "unknown"),
    ):
        with pytest.raises(PromptMissing):
            await core.get_prompt_settings(sid, agent_id=agent)
    for scope in (
        ExecutionContext(session_id="elsewhere"),
        ExecutionContext(session_id=session.id, conversation_id="other"),
        ExecutionContext(session_id=session.id, agent_id="child"),
    ):
        with execution_context_scope(scope), pytest.raises(PromptMissing):
            await core.get_prompt_settings(session.id)
    assert set(store.base_path.iterdir()) == before
    assert store.current_session is session


@pytest.mark.asyncio
async def test_custom_prompt_is_opaque_and_public_controls_cannot_replace_it(
    active: tuple[PenguinCore, SessionManager, Session],
) -> None:
    core, _, session = active
    core.set_system_prompt("application-provided secret instruction")
    current = await core.get_prompt_settings(session.id)
    assert current.custom and current.sections[0].name == "custom"
    assert "secret" not in current.model_dump_json()
    with pytest.raises(PromptConflict):
        await core.update_prompt_settings(session.id, change(current, work_mode="chat"))
    assert "application-provided" in core.get_rendered_prompt().text


@pytest.mark.asyncio
async def test_settings_follow_deletion_replacement_and_rollback(
    active: tuple[PenguinCore, SessionManager, Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, store, session = active
    sid = session.id
    old = await core.get_prompt_settings(sid)
    selected = await core.update_prompt_settings(sid, change(old, work_mode="plan"))
    path = session_path(store.base_path, sid, "prompt")
    replacement = Session(id=sid, created_at=session.created_at)
    with locked_copies(store, [store]) as copies:
        with monkeypatch.context() as patch:
            real = store.save_session
            patch.setattr(
                store,
                "save_session",
                lambda entry: real(entry) if entry.id == sid else False,
            )
            with pytest.raises(OSError):
                copies.install(
                    [
                        StoredSession(store, Session(id="root")),
                        StoredSession(store, replacement),
                    ]
                )
    assert await core.get_prompt_settings(sid) == selected
    with pytest.raises(ValueError, match="replaced or deleted"):
        store.require_writable_session(replacement)
    with locked_copies(store, [store]) as copies:
        fresh = Session(id=sid, created_at=session.created_at)
        copies.install([StoredSession(store, fresh)])
    assert not path.exists()
    assert (await core.get_prompt_settings(sid)).dimensions == old.dimensions
    await core.update_prompt_settings(
        sid, change(await core.get_prompt_settings(sid), work_mode="plan")
    )
    assert path.exists() and store.delete_session(sid)
    assert not path.exists()
    with pytest.raises(PromptMissing):
        await core.get_prompt_settings(sid)


@pytest.mark.asyncio
async def test_failed_primary_delete_retains_preferences_and_index(
    active: tuple[PenguinCore, SessionManager, Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, store, session = active
    initial = await core.get_prompt_settings(session.id)
    selected = await core.update_prompt_settings(
        session.id, change(initial, work_mode="review")
    )
    primary = session_path(store.base_path, session.id)
    original = type(primary).unlink

    def fail_primary(path: Path, missing_ok: bool = False) -> None:
        if path == primary:
            raise PermissionError("Failed primary delete")
        original(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(type(primary), "unlink", fail_primary)
        assert not store.delete_session(session.id)
    assert session.id in store.session_index
    assert primary.exists()
    assert await core.get_prompt_settings(session.id) == selected


@pytest.mark.asyncio
async def test_invalid_settings_and_indirect_file_fail_closed(
    active: tuple[PenguinCore, SessionManager, Session], tmp_path: Path
) -> None:
    core, store, session = active
    old = await core.get_prompt_settings(session.id)
    path = session_path(store.base_path, session.id, "prompt")
    path.write_text("not valid JSON", encoding="utf-8")
    with pytest.raises(PromptUnavailable):
        await core.update_prompt_settings(session.id, change(old, work_mode="chat"))
    assert path.read_text(encoding="utf-8") == "not valid JSON"
    path.unlink()
    target = tmp_path / "do-not-edit.txt"
    target.write_text(_PRIVATE, encoding="utf-8")
    try:
        os.link(target, path)
    except OSError:
        pytest.skip("Hard links unavailable")
    with pytest.raises(PromptUnavailable):
        await core.update_prompt_settings(session.id, change(old, work_mode="chat"))
    assert target.read_text(encoding="utf-8") == _PRIVATE
