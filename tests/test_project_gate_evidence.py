"""The gate inspects actual case outcomes and dispatches only approved checks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from penguin.project.exceptions import ValidationError
from penguin.project.gate_commands import run_check, run_recipe
from penguin.project.validation_manager import ValidationManager


@pytest.mark.parametrize(
    ("body", "passed", "executed"),
    [
        ("def test_ok(): assert True", True, 1),
        ("def test_bad(): assert False", False, 1),
        ("import pytest\ndef test_skip(): pytest.skip('no')", False, 0),
        ("def no_tests(): pass", False, 0),
    ],
)
@pytest.mark.asyncio
async def test_actual_pytest_report(tmp_path, body, passed, executed, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_example.py").write_text(body)
    (tmp_path / "test_unrelated.py").write_text("def test_failure(): assert False")
    result = await ValidationManager(tmp_path).validate_task_completion(
        SimpleNamespace(acceptance_criteria=["Verify the result"]),
        ["test_example.py"],
    )
    assert result["validated"] is passed
    assert result["acceptance_criteria_gate_passed"] is passed
    assert result["evidence"]["executed"] == executed
    assert result["evidence"]["targeted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("file", ["../test_unsafe.py", "/test_a.py", r"C:\test_b.py"])
async def test_no_paths_outside_workspace(tmp_path, file):
    tools = SimpleNamespace(execute_tool_async=AsyncMock())
    result = await ValidationManager(tmp_path, tools=tools).validate_task_completion(
        SimpleNamespace(), [file]
    )
    assert not result["validated"]
    tools.execute_tool_async.assert_not_called()


@pytest.mark.asyncio
async def test_zero_exit_and_forged_console_summary_are_insufficient(tmp_path):
    tools = SimpleNamespace(
        execute_tool_async=AsyncMock(
            return_value={
                "status": "completed",
                "process_status": "exited",
                "output": "100 passed",
                "returncode": 0,
            }
        )
    )
    result = await ValidationManager(tmp_path, tools=tools).validate_task_completion(
        SimpleNamespace(), []
    )
    assert result["evidence"]["pytest_exit_code"] == 0
    assert not result["validated"]


@pytest.mark.asyncio
async def test_prevalidate_all_steps_and_require_permission(tmp_path):
    tools = SimpleNamespace(execute_tool_async=AsyncMock(return_value="denied"))
    recipe = {"name": "try", "steps": [{"shell": "first"}, {"unknown": "second"}]}
    with pytest.raises(ValidationError, match="Unsupported"):
        await run_recipe(recipe, tools, tmp_path)
    tools.execute_tool_async.assert_not_called()
    recipe["steps"].pop()
    with pytest.raises(ValidationError, match="tool manager"):
        await run_recipe(recipe, None, tmp_path)
    with pytest.raises(ValidationError, match="denied"):
        await run_recipe(recipe, tools, tmp_path)
    tools.execute_tool_async.assert_awaited_once()


@pytest.mark.asyncio
async def test_use_waits_for_exit_and_stops_after_failure(tmp_path):
    tools = SimpleNamespace(
        execute_tool_async=AsyncMock(
            side_effect=[
                {"status": "completed", "process_status": "running", "process_id": "p"},
                {"status": "error", "process_status": "exited", "returncode": 1},
            ]
        )
    )
    recipe = {"name": "try", "steps": [{"shell": "first"}, {"shell": "second"}]}
    result = await run_recipe(recipe, tools, tmp_path)
    assert not result["success"]
    assert result["steps"] == [{"index": 1, "type": "shell", "returncode": 1}]
    calls = tools.execute_tool_async.await_args_list
    assert [call.args[0] for call in calls] == ["execute_command", "process_poll"]
    assert calls[0].args[2]["directory"] == str(tmp_path.resolve())
    assert calls[1].args[1]["process_id"] == "p"


@pytest.mark.asyncio
async def test_check_cancellation_stops_owned_process(tmp_path):
    started = asyncio.Event()
    stopped = []

    async def execute(name, arguments, context):
        if name == "process_poll":
            started.set()
            await asyncio.Future()
        if name == "process_stop":
            stopped.append(arguments["process_id"])
        return {"status": "completed", "process_status": "running", "process_id": "p"}

    tools = SimpleNamespace(execute_tool_async=execute)
    check = asyncio.create_task(run_check(tools, tmp_path, "command", timeout=5))
    await asyncio.wait_for(started.wait(), 2)
    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check
    assert stopped == ["p"]
