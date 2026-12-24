"""Tests for multi-hunk atomic edits on edit_file and parallel disjoint-file edits."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from penguin.tools.arbiter import ResourceArbiter, execute_tool_calls_concurrent
from penguin.tools.editing.service import EditService
from penguin.tools.runtime import ToolCall
from penguin.tools.tool_manager import ToolManager
from penguin.utils.parser import parse_edit_file_payload


def test_edit_file_multi_hunk_applies_atomically_in_one_call(tmp_path: Path) -> None:
    doc = tmp_path / "AGENTS.md"
    doc.write_text(
        "# Repo\n\n"
        "Framework: Next.js 15\n"
        "Backend: single server.ts\n"
        "Cache: none\n"
        "TODO: old\n"
        "TODO: old\n",
        encoding="utf-8",
    )
    service = EditService(workspace_root=str(tmp_path))
    result = service.edit_file(
        "AGENTS.md",
        edits=[
            {"old_string": "Framework: Next.js 15", "new_string": "Framework: Next.js 16"},
            {"old_string": "Backend: single server.ts", "new_string": "Backend: main.ts + bootstrap/"},
            {"old_string": "Cache: none", "new_string": "Cache: optional Redis backplane"},
            {"old_string": "TODO: old", "new_string": "DONE: updated", "replace_all": True},
        ],
    )
    assert result.ok is True
    assert result.data["edits_applied"] == 4
    assert result.data["matches_replaced"] == 5
    updated = doc.read_text(encoding="utf-8")
    assert "Next.js 16" in updated
    assert "main.ts + bootstrap/" in updated
    assert "optional Redis backplane" in updated
    assert updated.count("DONE: updated") == 2


def test_edit_file_multi_hunk_fails_atomically_without_partial_writes(
    tmp_path: Path,
) -> None:
    doc = tmp_path / "doc.md"
    original = "line A\nline B\nline C\n"
    doc.write_text(original, encoding="utf-8")
    service = EditService(workspace_root=str(tmp_path))

    result = service.edit_file(
        "doc.md",
        edits=[
            {"old_string": "line A", "new_string": "line A2"},
            {"old_string": "line B", "new_string": "line B2"},
            {"old_string": "NON_EXISTENT_HUNK", "new_string": "X"},
        ],
    )
    assert result.ok is False
    assert "edits[2]" in result.error
    # Zero partial writes on disk!
    assert doc.read_text(encoding="utf-8") == original


def test_tool_manager_and_parser_support_edit_file_multi_hunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_YOLO", "1")
    target = tmp_path / "notes.md"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

    parsed = parse_edit_file_payload(
        json.dumps(
            {
                "path": "notes.md",
                "edits": [
                    {"old_string": "alpha", "new_string": "ALPHA"},
                    {"old_string": "gamma", "new_string": "GAMMA"},
                ],
            }
        )
    )
    assert "error" not in parsed
    assert len(parsed["edits"]) == 2

    tm = ToolManager({}, lambda *_a: None, fast_startup=True)
    raw = tm.execute_tool(
        "edit_file",
        {
            "path": "notes.md",
            "edits": [
                {"old_string": "alpha", "new_string": "ALPHA"},
                {"old_string": "gamma", "new_string": "GAMMA"},
            ],
        },
        {"directory": str(tmp_path), "project_root": str(tmp_path)},
    )
    payload = json.loads(raw)
    assert payload["success"] is True
    assert target.read_text(encoding="utf-8") == "ALPHA\nbeta\nGAMMA\n"


@pytest.mark.asyncio
async def test_parallel_edit_file_waves_run_concurrently_on_disjoint_files(
    tmp_path: Path,
) -> None:
    service = EditService(workspace_root=str(tmp_path))
    for i in range(4):
        (tmp_path / f"doc_{i}.md").write_text(f"v1-{i}\n", encoding="utf-8")

    arbiter = ResourceArbiter()
    in_flight = 0
    peak = 0

    async def _exec(tc: ToolCall) -> str:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.03)
        args = tc.arguments if isinstance(tc.arguments, dict) else json.loads(tc.arguments)
        res = service.edit_file(args["path"], edits=args["edits"])
        in_flight -= 1
        return res.render_legacy_output()

    calls = [
        ToolCall(
            id=f"e{i}",
            name="edit_file",
            arguments={
                "path": f"doc_{i}.md",
                "edits": [{"old_string": f"v1-{i}", "new_string": f"v2-{i}"}],
            },
            source="responses",
        )
        for i in range(4)
    ]
    results = await execute_tool_calls_concurrent(
        calls, _exec, arbiter=arbiter, max_concurrency=4
    )
    assert len(results) == 4
    assert peak == 4
    for i in range(4):
        assert (tmp_path / f"doc_{i}.md").read_text(encoding="utf-8") == f"v2-{i}\n"
