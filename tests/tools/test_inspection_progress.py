"""Distinguish redundant reads from execution identity and useful verification."""

from __future__ import annotations

from typing import Any

import pytest

from penguin.engine import LoopState
from penguin.tools.inspection_progress import InspectionProgress
from penguin.tools.runtime import tool_results_loop_identity
from tests.test_engine_task_finish_contract import _ScriptedTaskEngine


def _command(command: str, **kwargs: Any) -> dict[str, Any]:
    return {
        "action": "execute_command",
        "tool_arguments": {"command": command},
        "status": "completed",
        "result": "",
        **kwargs,
    }


@pytest.mark.asyncio
async def test_reordered_reads_advise_once_and_allow_a_distinct_next_step() -> None:
    status = _command("git status --short")
    diff = _command("git diff --stat")
    batches = [
        [status, diff],
        [diff, status],
        [status],
        [diff],
        [status],
        [diff],
        [{"action": "edit_file", "result": "Applied"}],
        [_command("uv run pytest -q tests/test_anchor.py", result="1 passed")],
    ]
    engine = _ScriptedTaskEngine(
        [
            {"assistant_response": f"Step {index}", "action_results": batch}
            for index, batch in enumerate(batches)
        ]
        + [{"assistant_response": "Finished.", "action_results": []}]
    )
    result = await engine.run_response("Work", streaming=False, max_iterations=15)
    assert result["status"] == "completed"
    assert engine.provider_calls == len(batches) + 1
    messages = engine.test_conversation_manager.get_current_session().messages
    notes = [m for m in messages if m.metadata.get("type") == "unchanged_inspections"]
    assert len(notes) == 1
    assert "git" not in notes[0].content
    assert "retained evidence" in notes[0].content


@pytest.mark.asyncio
async def test_changing_results_under_identical_preamble_are_progress() -> None:
    engine = _ScriptedTaskEngine(
        [
            {
                "assistant_response": "Checking again.",
                "action_results": [_command("git diff", result=f"diff {i}")],
            }
            for i in range(5)
        ]
        + [{"assistant_response": "Finished.", "action_results": []}]
    )
    result = await engine.run_response("Work", streaming=False, max_iterations=10)
    assert result["status"] == "completed"
    assert engine.provider_calls == 6


@pytest.mark.parametrize(
    "other",
    [
        _command("git status", result="M hello.py"),
        _command("git status", status="error"),
        _command("git diff"),
        _command("git add README.md"),
        _command("git status", process_status="running"),
        {"action": "process_poll", "process_id": "a"},
        {"action": "edit_file", "status": "failed"},
    ],
)
def test_change_or_unknown_progress_resets_evidence(other: dict[str, Any]) -> None:
    progress = InspectionProgress()
    original = tool_results_loop_identity([_command("git status")])
    assert not progress.observe(original)
    assert not progress.observe(original)
    assert not progress.observe(tool_results_loop_identity([other]))
    assert not progress.observe(original)


def test_same_input_with_oscillating_contents_never_counts_as_unchanged() -> None:
    progress = InspectionProgress()
    for i in range(15):
        identity = tool_results_loop_identity(
            [_command("git status", result=str(i % 2))]
        )
        assert not progress.observe(identity)


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest -q tests/test_anchor.py",
        "npm test",
        "go test ./...",
    ],
)
def test_intentional_successful_verification_can_repeat(command: str) -> None:
    state = LoopState()
    for _ in range(6):
        assert state.check_empty_tool_only("", [_command(command)]) == (False, None)


@pytest.mark.parametrize(
    "command", ["uv run pytest || echo fail", "npm test; git add ."]
)
def test_composite_commands_do_not_get_a_verification_exemption(command: str) -> None:
    state = LoopState()
    for _ in range(3):
        stop, reason = state.check_empty_tool_only("", [_command(command)])
    assert stop and reason == "repeated_empty_tool_only_iterations"


def test_bookkeeping_is_bounded_and_per_run() -> None:
    state = LoopState()
    for index in range(500):
        assert not state.inspections.observe(
            tool_results_loop_identity([_command(f"git diff -- detail-{index}.py")])
        )
    assert len(state.inspections._observations) <= 64
    assert "detail-" not in repr(state.inspections)
    state.reset()
    assert not state.inspections._observations
