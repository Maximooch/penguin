"""Local controls do not boot a provider, invoke an OS service or echo prompts."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest

from penguin.cli.entrypoint import main
from penguin.system.execution_context import ExecutionContext, execution_context_scope

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.daemon.state import Layout


@pytest.fixture
def spec(tmp_path: Path) -> Path:
    file = tmp_path / "report.json"
    file.write_text(
        json.dumps(
            {
                "id": "daily",
                "provider": "fixture",
                "model": "test-model",
                "cron_expression": "0 9 * * 1-5",
                "prompt": "Do not display this",
                "maximum_micros": 1000,
                "max_runs": 2,
            }
        ),
        encoding="utf-8",
    )
    return file


def test_schedule_controls_do_not_dispatch_or_echo_prompts(
    layout: Layout, spec: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def invoke(*args: str) -> dict:
        assert main(["schedule", *args]) == 0
        output = capsys.readouterr()
        assert "Do not display this" not in output.out + output.err
        return json.loads(output.out)

    assert invoke("list") == {"jobs": []}
    assert not layout.directory.exists()
    assert not (layout.workspace / "projects.db").exists()
    assert invoke("add", "--spec", str(spec))["scheduled"] is True
    [job] = invoke("list")["jobs"]
    assert job["id"] == "daily" and job["remaining_runs"] == 2
    assert "prompt" not in job
    assert invoke("history", "daily") == {"attempts": []}
    assert invoke("pause", "daily")["paused"] is True
    assert invoke("list")["jobs"][0]["pause_reason"] == "paused"
    assert invoke("resume", "daily")["paused"] is False
    assert invoke("remove", "daily")["removed"] is True
    assert invoke("remove", "daily")["removed"] is False
    assert invoke("list") == {"jobs": []}
    assert not layout.pid.exists()


@pytest.mark.parametrize(
    "kind", ["invalid", "missing", "unknown", "duplicate", "size", "link"]
)
def test_rejects_ambiguous_or_unsafe_operator_inputs(
    layout: Layout,
    spec: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    fields = json.loads(spec.read_text(encoding="utf-8"))
    if kind == "invalid":
        spec.write_text('{"prompt": "Do not display this"', encoding="utf-8")
    elif kind == "missing":
        del fields["max_runs"]
        spec.write_text(json.dumps(fields), encoding="utf-8")
    elif kind == "unknown":
        fields["allow_tools"] = True
        spec.write_text(json.dumps(fields), encoding="utf-8")
    elif kind == "duplicate":
        spec.write_text('{"max_runs":3,' + json.dumps(fields)[1:], encoding="utf-8")
    elif kind == "size":
        spec.write_bytes(b"x" * 65537)
    elif kind == "link":
        os.link(spec, spec.with_name("alt"))
    assert main(["cli", "schedule", "add", "--spec", str(spec)]) == 1
    captured = capsys.readouterr()
    assert "Do not display this" not in captured.out + captured.err
    assert not layout.directory.exists()


def test_in_process_agent_cannot_register_an_unattended_job(
    layout: Layout,
    spec: Path,
) -> None:
    with execution_context_scope(ExecutionContext(session_id="conversation")):
        assert main(["schedule", "add", "--spec", str(spec)]) == 1
    assert not layout.directory.exists()
