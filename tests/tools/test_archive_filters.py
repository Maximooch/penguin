"""Local archive lookup keeps canonical positions, visibility and caller authority."""

from __future__ import annotations

import json
import os
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.security.approval_owner import approval_owner_scope
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.core.archive_access import execute_archive_tool
from penguin.tools.core.conversation_archive import open_session, search
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path


def _save(root: Path, session: str, messages: list[Any]) -> Path:
    path = root / "conversations" / f"{session}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "id": session,
                "created_at": "2025-04-03T05:00:00Z",
                "last_active": "2025-04-10T08:00:00Z",
                "metadata": {"title": "Decisions", "private": "hidden"},
                "messages": messages,
            }
        ),
        encoding="utf-8",
    )
    return path


def _page(result: dict[str, Any]) -> list[int]:
    return [message["message_index"] for message in result["messages"]]


def test_date_bounds_are_inclusive_utc_and_support_missing_message_times(
    tmp_path: Path,
) -> None:
    _save(
        tmp_path,
        "old",
        [
            {
                "role": "user",
                "content": "note",
                "timestamp": "2025-04-02T22:59:59-01:00",
            },
            {
                "role": "assistant",
                "content": "note",
                "timestamp": "2025-04-02T23:00:00-01:00",
            },
            {
                "role": "user",
                "content": "note",
                "timestamp": "2025-04-03T23:59:59.999999Z",
            },
            {"role": "user", "content": "note", "timestamp": "2025-04-04T00:00:00Z"},
            {"role": "user", "content": "note"},
            {"role": "user", "content": "note", "timestamp": "unknown"},
        ],
    )
    dates = {"date_from": "2025-04-03", "date_to": "2025-04-03"}
    rows = search(tmp_path, "note", **dates)["results"]
    assert [r["message_index"] for r in rows] == [1, 2, 4]
    filtered = search(tmp_path, "note", roles=["assistant"], **dates)
    assert filtered["results"] == rows[:1]
    assert rows[0]["created_at"] == "2025-04-03T05:00:00Z"
    assert rows[0]["updated_at"] == "2025-04-10T08:00:00Z"
    assert rows[0]["title"] == "Decisions"
    instant = "2025-04-03T00:00:00+00:00"
    assert (
        search(tmp_path, "note", date_from=instant, date_to=instant)["results"]
        == rows[:1]
    )
    assert len(search(tmp_path, "note")["results"]) == 6


def test_order_count_density_stable_ties_and_precise_truncation(tmp_path: Path) -> None:
    for session in ("beta", "alpha"):
        path = _save(
            tmp_path,
            session,
            [
                {"role": "user", "content": "needle plus long text"},
                {"role": "assistant", "content": "needle"},
                {"role": "user", "content": "Needle NEEDLE other"},
            ],
        )
        os.utime(path, (1000, 1000))
    page = search(tmp_path, "needle", limit=6)
    assert not page["truncated"]
    rows = page["results"]
    assert [(r["session_id"], r["message_index"]) for r in rows] == [
        (session, idx) for idx in (2, 1, 0) for session in ("alpha", "beta")
    ]
    assert rows[0]["match_count"] == 2
    assert rows[0]["score"] > rows[2]["score"] > rows[4]["score"]
    assert len(search(tmp_path, "needle", case_sensitive=True)["results"]) == 4
    first = search(tmp_path, "needle", limit=1)
    assert first["truncated"] and first["results"] == rows[:1]


def test_unicode_excerpt_and_private_projection(tmp_path: Path) -> None:
    _save(
        tmp_path,
        "old",
        [
            {"role": "user", "content": "ß" * 300 + "needle" + "." * 500},
            {
                "role": "user",
                "content": "private",
                "metadata": {"visibility": "internal"},
            },
            {"role": "system", "category": "INTERNAL", "content": "private"},
            {
                "role": "assistant",
                "content": [
                    {"type": "reasoning", "text": "private"},
                    {"type": "text", "text": "visible"},
                ],
            },
            {"role": ["user"], "content": "private"},
        ],
    )
    assert "needle" in search(tmp_path, "NEEDLE")["results"][0]["excerpt"]
    assert search(tmp_path, "private")["results"] == []
    page = open_session(tmp_path, "old", around_message=2, context_messages=1)
    assert _page(page) == [1, 2, 3]
    assert page["messages"][0] == {"message_index": 1, "redacted": True}
    assert page["messages"][2]["content"] == "visible"
    assert "private" not in repr(page)


def test_centered_and_forward_pages_use_raw_indices(tmp_path: Path) -> None:
    _save(
        tmp_path,
        "old",
        [
            {"id": f"m{i}", "role": "tool" if i % 2 else "assistant", "content": str(i)}
            for i in range(40)
        ],
    )

    def page(**kw: Any) -> dict[str, Any]:
        return open_session(tmp_path, "old", **kw)

    assert _page(page()) == list(range(10))
    assert _page(page(message_start=3, message_end=6)) == [3, 4, 5]
    assert _page(page(around_message=20)) == list(range(15, 26))
    assert _page(page(around_message=0, context_messages=1)) == [0, 1]
    assert _page(page(around_message=39, context_messages=1)) == [38, 39]
    assert _page(page(around_message=20, context_messages=10_000)) == list(range(6, 35))
    assert 20 in _page(page(around_message=20, limit=2))
    assert _page(page(around_message=20, context_messages=0)) == [20]
    minimal = page(around_message=2, limit=1, include_metadata=False)
    assert {"title", "path", "created_at"}.isdisjoint(minimal)
    assert minimal["messages"] == [
        {
            "message_index": 2,
            "role": "assistant",
            "content": "2",
            "content_truncated": False,
        }
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"roles": "assistant"},
        {"roles": ["tool"]},
        {"roles": []},
        {"date_from": "not a date"},
        {"date_to": "2025-02-29"},
        {"date_from": "2025-02-01", "date_to": "2025-01-01"},
        {"case_sensitive": "false"},
    ],
)
def test_invalid_search_filters_fail_before_scan(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        search(tmp_path, "term", **options)


@pytest.mark.parametrize(
    "options",
    [
        {"message_end": 1, "message_start": 2},
        {"around_message": -1},
        {"around_message": 1},
        {"around_message": False},
        {"around_message": 0, "message_start": 2},
        {"around_message": 0, "message_end": 1},
        {"around_message": 0, "context_messages": -1},
        {"include_metadata": "yes"},
    ],
)
def test_invalid_page_bounds(tmp_path: Path, options: dict[str, Any]) -> None:
    _save(tmp_path, "old", [{"role": "user", "content": "ok"}])
    with pytest.raises(ValueError):
        open_session(tmp_path, "old", **options)


def _manager(root: Path) -> ToolManager:
    _save(
        root,
        "old",
        [
            {"role": "user", "content": "remember"},
            {"role": "assistant", "content": "remember twice, remember"},
        ],
    )
    manager = ToolManager({}, lambda *_args: None, fast_startup=True)
    manager.workspace_root = str(root)
    return manager


def test_tool_schemas_and_dispatch_match_filters(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    tools = {tool["name"]: tool for tool in manager.get_local_tools()}
    assert {"date_from", "date_to", "roles"} <= set(
        tools["conversation_search"]["input_schema"]["properties"]
    )
    assert {
        "around_message",
        "message_end",
        "context_messages",
        "include_metadata",
    } <= set(tools["conversation_open"]["input_schema"]["properties"])
    found = manager.execute_tool(
        "conversation_search",
        {"query": "remember", "roles": ["assistant"], "date_to": "2025-04-03"},
    )
    assert [row["message_index"] for row in found["results"]] == [1]
    opened = manager.execute_tool(
        "conversation_open",
        {"session_id": "old", "around_message": 1, "context_messages": 0},
    )
    assert _page(opened) == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", ["child", "child_session", "owner", "roots"])
async def test_private_archive_blocked_during_discovery_and_dispatch(
    tmp_path: Path, restriction: str
) -> None:
    manager = _manager(tmp_path)
    child = SimpleNamespace(session=SimpleNamespace(id="child-session"))
    manager._core = SimpleNamespace(
        conversation_manager=SimpleNamespace(
            sub_agent_parent={"child": "default"},
            agent_sessions={"default": object(), "child": child},
        )
    )
    context = ExecutionContext(
        agent_id="child" if restriction == "child" else "default",
        conversation_id="child-session" if restriction == "child_session" else "local",
        allowed_roots=(str(tmp_path / "other"),) if restriction == "roots" else None,
    )
    owner = (
        approval_owner_scope("authenticated")
        if restriction == "owner"
        else nullcontext()
    )
    with execution_context_scope(context), owner:
        names = {tool["name"] for tool in manager.get_local_tools()}
        assert names.isdisjoint({"conversation_search", "conversation_open"})
        for name, params in (
            ("conversation_search", {"query": "remember"}),
            ("conversation_open", {"session_id": "old"}),
        ):
            assert "permission_denied" in str(manager.execute_tool(name, params))
            assert "permission_denied" in str(
                await manager.execute_tool_async(name, params)
            )


def test_post_approval_target_change_is_denied(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    original = str(tmp_path / "conversations")
    manager.workspace_root = str(tmp_path / "another")
    result = execute_archive_tool(
        manager,
        "conversation_search",
        {"query": "remember", "_archive_root": original},
        {},
    )
    assert result["error"] == "permission_denied"
