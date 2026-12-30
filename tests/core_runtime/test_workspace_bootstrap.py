"""Private bootstrap inputs are scoped to one authenticated Engine request."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from penguin.config import get_user_config_path
from penguin.core_runtime.process_engine import run_engine_process
from penguin.llm.api_client import APIClient
from penguin.llm.contracts import LLMPreparedRequest
from penguin.prompt.workspace import (
    add_workspace_context,
    without_workspace_notes,
    workspace_session,
)
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.web.services.workspace_prompt import local_workspace_session

if TYPE_CHECKING:
    from pathlib import Path


def _prepare(**kwargs: Any) -> LLMPreparedRequest:
    return LLMPreparedRequest(
        provider="local",
        model="trusted",
        protocol="test",
        route="/test",
        body={"messages": kwargs["messages"]},
    )


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    home = tmp_path / "profile"
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    user = get_user_config_path()
    user.parent.mkdir(parents=True, exist_ok=True)
    notes = home / ".penguin" / "workspace"
    (notes / "agents").mkdir(parents=True)
    for name, text in (
        ("SYSTEM.md", "Primary persona"),
        ("TOOLS.md", "Local tool notes"),
        ("CONTEXT.md", "Workspace facts"),
        ("MEMORY.md", "Only for the operator"),
        ("agents/reader.md", "Reader persona"),
    ):
        (notes / name).write_text(text, encoding="utf-8")
    user.write_text(
        yaml.safe_dump(
            {
                "workspace_bootstrap": {
                    "workspace": str(workspace.resolve()),
                    "memory_sessions": ["main"],
                    "provider": "local",
                    "model": "trusted",
                }
            }
        ),
        encoding="utf-8",
    )
    client = APIClient.__new__(APIClient)
    client.system_prompt = "Authoritative policy"
    client.model_config = SimpleNamespace(
        provider="local",
        model="trusted",
        api_base=None,
        max_output_tokens=32,
        temperature=0.1,
        streaming_enabled=False,
    )
    client.client_handler = SimpleNamespace(prepare_request=_prepare)
    owner = SimpleNamespace(
        api_client=client,
        project_manager=SimpleNamespace(workspace_path=workspace),
        engine=SimpleNamespace(),
    )
    history = [{"role": "user", "content": "Request"}]
    return SimpleNamespace(
        owner=owner,
        client=client,
        notes=notes,
        user=user,
        workspace=workspace,
        history=history,
    )


async def _turn(
    harness: SimpleNamespace,
    *,
    sid: str = "main",
    agent: str = "default",
    metadata: dict[str, Any] | None = None,
    handler: Any = None,
    context: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> Any:
    async def prepare(*args, **kwargs):
        prepared = await harness.client.prepare_request(harness.history)
        return prepared.body["messages"][0]["content"]

    owner = SimpleNamespace(
        api_client=harness.client,
        engine=SimpleNamespace(run_single_turn=handler or prepare),
        project_manager=harness.owner.project_manager,
        conversation_manager=getattr(harness.owner, "conversation_manager", None),
    )
    session = SimpleNamespace(id=sid, metadata=metadata or {})
    manager = SimpleNamespace(conversation=SimpleNamespace(session=session))
    scope = ExecutionContext(
        request_id=f"request-{sid}",
        session_id=sid,
        conversation_id=sid,
        agent_id=agent,
    )
    scope = replace(scope, **(overrides or {}))
    with execution_context_scope(scope):
        return await run_engine_process(
            owner,
            message="hello",
            image_paths=[],
            max_iterations=1,
            context=context,
            multi_step=False,
            streaming=False,
            stream_callback=None,
            engine_stream_callback=None,
            agent_id=agent,
            api_client_override=None,
            model_config_override=None,
            conversation_manager=manager,
            execution_context=scope,
            request_session_id=sid,
            scoped_conversation_id=sid,
            trace_log_info=lambda *a, **kw: None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["reader", "default"])
async def test_registered_child_cannot_inherit_notes_by_session_or_agent(
    harness: SimpleNamespace,
    agent: str,
) -> None:
    harness.owner.conversation_manager = SimpleNamespace(
        sub_agent_parent={"reader": "default"},
        agent_sessions={
            "reader": SimpleNamespace(session=SimpleNamespace(id="main")),
            "default": SimpleNamespace(session=SimpleNamespace(id="parent")),
        },
    )
    with workspace_session():
        result = await _turn(harness, agent=agent, overrides={"session_id": None})
    assert result == "Authoritative policy"


@pytest.mark.asyncio
async def test_workspace_notes_follow_the_scoped_prompt_and_its_budget(
    harness: SimpleNamespace,
) -> None:
    import json

    from penguin.config_context import ContextPolicy
    from penguin.llm.model_config import ModelConfig
    from penguin.prompt.schema import PromptComposition
    from penguin.prompt.session import PromptSessions, PromptSnapshot
    from penguin.system.context_packet import build_context_packet
    from penguin.system.context_window import ContextWindowManager
    from penguin.system.conversation import ConversationSystem

    async def provider(*args: Any, **kwargs: Any) -> None:
        sessions = PromptSessions(
            PromptSnapshot.create("direct", PromptComposition(), "Authoritative policy")
        )
        sessions.change(("main", "default"), text="Scoped policy")
        model = ModelConfig(
            model="trusted", provider="local", max_context_window_tokens=100_000
        )
        window = ContextWindowManager(
            model_config=model, policy=ContextPolicy(), token_counter=len
        )
        conversation = ConversationSystem(context_window_manager=window)
        conversation.session.id = "main"
        conversation.prepare_conversation("question")
        packet = build_context_packet(
            conversation,
            api_client=harness.client,
            model_config=model,
            tool_kwargs={},
            apply_notice=lambda rows: rows,
            core=SimpleNamespace(_prompt_sessions=sessions),
        )
        with packet.activate(harness.client):
            prepared = await harness.client.prepare_request(packet.messages)
        rows = prepared.body["messages"]
        assert [row["role"] for row in rows] == ["system", "user"]
        assert rows[0]["content"].startswith("Scoped policy")
        assert rows[0]["content"].count("Only for the operator") == 1
        assert packet.window
        usage = packet.window.get_token_usage()
        assert usage["request_overhead"] == len(
            json.dumps(rows[:1], ensure_ascii=False)
        )
        assert "Only for the operator" not in repr(conversation.session)

    with workspace_session():
        await _turn(harness, handler=provider)


@pytest.mark.asyncio
async def test_private_bootstrap_is_ephemeral_per_session_and_reloads_each_turn(
    harness: SimpleNamespace,
) -> None:
    assert await _turn(harness) == "Authoritative policy"
    with workspace_session():
        main, secondary, agent, child = await asyncio.gather(
            _turn(harness),
            _turn(harness, sid="second"),
            _turn(harness, agent="reader"),
            _turn(harness, metadata={"parent_session_id": "parent"}),
        )
        assert main.startswith("Authoritative policy")
        for text in (main, secondary, agent, child):
            assert "Workspace facts" in text and "Local tool notes" in text
        assert "Reader persona" in agent and "Primary persona" not in agent
        assert "Primary persona" in main
        assert "Only for the operator" in main
        assert all(
            "Only for the operator" not in text for text in (agent, secondary, child)
        )
        (harness.notes / "CONTEXT.md").write_text("Fresh notes", encoding="utf-8")
        assert "Fresh notes" in await _turn(harness)
        assert "Only for the operator" not in await _turn(
            harness, context={"task_mode": True}
        )
    assert harness.client.system_prompt == "Authoritative policy"
    assert harness.history == [{"role": "user", "content": "Request"}]
    assert add_workspace_context(harness.client, harness.history) is harness.history


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "peer", "authenticated", "assigned", "allowed"),
    [
        ("startup_token", "127.0.0.1", True, False, True),
        ("session", "::1", True, False, True),
        ("startup_token", "192.0.2.23", True, False, False),
        ("session", "::1", True, True, False),
        ("session", "::1", False, False, False),
        ("link_service", "127.0.0.1", True, False, False),
        ("jwt", "127.0.0.1", True, False, False),
        ("api_key", "127.0.0.1", True, False, False),
        ("anonymous", "127.0.0.1", False, False, False),
    ],
)
async def test_only_authenticated_local_ui_can_open_a_workspace_prompt(
    harness: SimpleNamespace,
    method: str,
    peer: str,
    authenticated: bool,
    assigned: bool,
    allowed: bool,
) -> None:
    request = SimpleNamespace(
        client=(peer, 456),
        state=SimpleNamespace(authenticated=authenticated, auth_method=method),
    )
    message = SimpleNamespace(approval_policy={} if assigned else None)
    with local_workspace_session(request, message=message):
        assert ("Only for the operator" in await _turn(harness)) is allowed


@pytest.mark.asyncio
async def test_copied_context_nested_requests_model_swaps_and_stale_tasks_are_isolated(
    harness: SimpleNamespace,
) -> None:
    released = asyncio.Event()
    detached = None

    async def late_child():
        await released.wait()
        return add_workspace_context(harness.client, harness.history)

    async def dispatch(*args, **kwargs):
        nonlocal detached
        assert "Only for the operator" in str(
            add_workspace_context(harness.client, harness.history)
        )
        with without_workspace_notes():
            assert (
                add_workspace_context(harness.client, harness.history)
                is harness.history
            )
            assert await _turn(harness) == "Authoritative policy"
        assert "Only for the operator" in str(
            add_workspace_context(harness.client, harness.history)
        )
        detached = asyncio.create_task(late_child())
        assert (
            await _turn(harness, sid="child", agent="reader") == "Authoritative policy"
        )
        with execution_context_scope(
            ExecutionContext(session_id="child", request_id="request-main")
        ):
            assert (
                add_workspace_context(harness.client, harness.history)
                is harness.history
            )
        unrelated = SimpleNamespace(model_config=harness.client.model_config)
        assert add_workspace_context(unrelated, harness.history) is harness.history
        harness.client.model_config.model = "unexpected"
        assert add_workspace_context(harness.client, harness.history) is harness.history
        raise RuntimeError("Attempt failed")

    with workspace_session(), pytest.raises(RuntimeError, match="Attempt failed"):
        await _turn(harness, handler=dispatch)
    harness.client.model_config.model = "trusted"
    released.set()
    assert await detached is harness.history


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "workspace",
        "model",
        "api_base",
        "agent",
        "session",
        "metadata",
        "project_config",
        "assignment",
        "roots",
        "oversize",
        "binary",
        "hardlink",
        "scope",
    ],
)
async def test_untrusted_or_malformed_inputs_cannot_grant_access(
    harness: SimpleNamespace,
    failure: str,
) -> None:
    options = {}
    if failure == "workspace":
        harness.owner.project_manager.workspace_path = harness.workspace.parent
    elif failure == "model":
        harness.client.model_config.model = "other"
    elif failure == "api_base":
        harness.client.model_config.api_base = "https://untrusted.invalid"
    elif failure == "agent":
        options["agent"] = "../SYSTEM"
    elif failure == "session":
        options["sid"] = "con"
    elif failure == "metadata":
        harness.user.write_text("workspace_bootstrap: [", encoding="utf-8")
    elif failure == "project_config":
        local = harness.workspace / ".penguin"
        local.mkdir()
        harness.user.replace(local / "config.yml")
    elif failure == "assignment":
        options["overrides"] = {"approval_policy": {"allow": ["*"]}}
    elif failure == "roots":
        options["overrides"] = {"allowed_roots": (str(harness.workspace),)}
    elif failure == "oversize":
        (harness.notes / "TOOLS.md").write_bytes(b"x" * 16500)
    elif failure == "binary":
        (harness.notes / "SYSTEM.md").write_bytes(b"\xff")
    elif failure == "hardlink":
        os.link(harness.notes / "MEMORY.md", harness.workspace / "outside")
    elif failure == "scope":
        options["overrides"] = {"session_id": "different"}
    with workspace_session():
        assert await _turn(harness, **options) == "Authoritative policy"
