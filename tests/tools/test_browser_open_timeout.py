"""End-to-end browser deadline tests using a controlled local helper process."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.tools import browser_harness_tools, browser_open
from penguin.tools.browser_harness_tools import BrowserHarnessAdapter
from penguin.tools.builtin_schemas import build_builtin_tool_schemas
from penguin.tools.runtime import ToolCall, execute_tool_calls_serially
from penguin.tools.tool_manager import ToolManager

_URL = "https://private.test/secret"
_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "browser_open_worker.py"


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BrowserHarnessAdapter:
    monkeypatch.setattr("penguin.tools.browser_backend.supports_harness", lambda: True)
    original = browser_open._worker_command()

    def fixture_command() -> list[str]:
        worker = original[-1]
        return [
            *original[:-1],
            str(_FIXTURE),
            worker,
            adapter.config["behavior"],
            str(tmp_path),
        ]

    adapter = BrowserHarnessAdapter(
        {
            "name": "controlled",
            "behavior": "ok",
            "cdp_ws": "ws://127.0.0.1:9222/devtools/browser/secret",
            "ownership_path": str(tmp_path / "owned.json"),
        }
    )
    monkeypatch.setattr(browser_open, "_worker_command", fixture_command)
    monkeypatch.setenv("SYNTHETIC_TOKEN", "never-in-child")
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    return adapter


def _events(root: Path) -> list[dict[str, Any]]:
    path = root / "events"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _alive(pid: int) -> bool:
    if os.name == "nt":
        import psutil

        return psutil.pid_exists(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    try:
        return not stat.exists() or stat.read_text().split(") ")[1][0] != "Z"
    except FileNotFoundError:
        return False


def _assert_reaped(root: Path) -> None:
    blocked = next(row for row in _events(root) if row["event"] == "blocked")
    deadline = time.monotonic() + 3
    for pid in (blocked["pid"], blocked["child"]):
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _alive(pid), f"Worker or descendant {pid} survived cleanup"
    assert browser_harness_tools._HELPERS_LOCK.acquire(timeout=2)
    browser_harness_tools._HELPERS_LOCK.release()


def test_isolated_load_timeout_preserves_partial_state_and_identity(
    fake: BrowserHarnessAdapter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BU_NAME", "previous-session")
    module = tmp_path / "browser_harness"
    module.mkdir()
    (module / "__init__.py").write_text(
        "raise AssertionError('untrusted')", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    fake.config["behavior"] = "load_timeout"
    with caplog.at_level(logging.INFO, logger=browser_open.__name__):
        result = fake.open_tab(_URL, timeout=3.25, operation_timeout=8)
    events = _events(tmp_path)
    assert all(e["isolated"] and e["clean"] and e["private"] for e in events)
    assert all(e["name"] == fake.name for e in events)
    assert [e["timeout"] for e in events if e["event"] == "wait"] == [3.25]
    assert result["status"] == "error" and result["error"] == "timeout"
    assert result["phase"] == "load" and result["timed_out"]
    assert result["timeout"] == 3.25 and result["operation_timeout"] == 8
    assert 0 < result["elapsed_seconds"] < 8
    assert result["target_id"] == "target-example"
    assert result["page_info"]["url"] == "https://controlled.example.test/"
    assert result["page_info"]["title"] == "Example"
    assert "body" not in result["page_info"]
    assert "browser_page_info" in result["next_step"]
    assert fake.ownership_store.is_owned(fake.name)
    assert "private.test" not in caplog.text and _URL not in json.dumps(result)
    assert "timeout=3.250" in caplog.text and "elapsed_seconds=" in caplog.text
    assert os.environ["BU_NAME"] == "previous-session"


@pytest.mark.parametrize("phase", ["startup", "new_tab", "load", "page_info"])
def test_wall_clock_deadline_stops_worker_and_descendant(
    fake: BrowserHarnessAdapter, tmp_path: Path, phase: str
) -> None:
    fake.config["behavior"] = f"hang_{phase}"
    started = time.monotonic()
    result = fake.open_tab(
        _URL, timeout=12, operation_timeout=1.5, wait=phase != "page_info"
    )
    assert time.monotonic() - started < 3.0
    assert result["status"] == "error" and result["timed_out"]
    assert result["elapsed_seconds"] >= 1.4
    assert result["phase"] == phase
    if phase == "load":
        assert result["page_info"]["title"] == "Example"
    if phase in {"load", "page_info"}:
        assert result["target_id"] == "target-example"
    _assert_reaped(tmp_path)
    assert fake.ownership_store.is_owned(fake.name) is (phase != "startup")


def test_lock_contention_counts_against_default_total_budget(
    fake: BrowserHarnessAdapter, tmp_path: Path
) -> None:
    with browser_harness_tools._HELPERS_LOCK:
        result = fake.open_tab(_URL, timeout=0.05)
    assert result["operation_timeout"] == result["timeout"] == 0.05
    assert result["phase"] == "lock" and result["timed_out"]
    assert not _events(tmp_path)


@pytest.mark.asyncio
async def test_async_abort_cancels_process_and_allows_next_real_dispatch(
    fake: BrowserHarnessAdapter, tmp_path: Path
) -> None:
    manager = ToolManager(
        {
            "browser": {
                "harness": {"name": fake.name, "ownership_path": fake.ownership_path}
            }
        },
        lambda *_args: None,
        fast_startup=True,
    )
    fake.config["behavior"] = "hang_load"
    call = asyncio.create_task(
        manager.execute_tool_async(
            "browser_open_tab", {"url": _URL, "timeout": 12, "operation_timeout": 20}
        )
    )
    try:
        deadline = time.monotonic() + 6
        while not any(e["event"] == "blocked" for e in _events(tmp_path)):
            assert not call.done(), call.result()
            assert time.monotonic() < deadline
            await asyncio.sleep(0.02)
    finally:
        call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(call, timeout=1)
    await asyncio.to_thread(_assert_reaped, tmp_path)
    fake.config["behavior"] = "ok"
    response = await manager.execute_tool_async(
        "browser_open_tab", {"url": _URL, "wait": False, "operation_timeout": 8}
    )
    assert response["status"] == "completed"
    assert response["loaded"] is None and response["identity"]["bu_name"] == fake.name
    assert "BU_CDP_WS" not in response["identity"]["env"]
    assert sum(e["event"] == "wait" for e in _events(tmp_path)) == 1


@pytest.mark.asyncio
async def test_async_queue_time_is_part_of_the_budget() -> None:
    reached = asyncio.Event()

    async def queued() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            reached.set()

    result = await browser_open.dispatch_open_tab({"operation_timeout": 0.03}, queued)
    assert result["phase"] == "queue" and result["timed_out"]
    assert reached.is_set()


@pytest.mark.asyncio
async def test_structured_browser_error_survives_native_replay(
    fake: BrowserHarnessAdapter,
) -> None:
    fake.config["behavior"] = "loading"
    manager = ToolManager(
        {
            "browser": {
                "harness": {"name": fake.name, "ownership_path": fake.ownership_path}
            }
        },
        lambda *_args: None,
        fast_startup=True,
    )
    call = ToolCall("tab", "browser_open_tab", {"url": _URL, "timeout": 8}, "responses")
    [result] = await execute_tool_calls_serially(
        [call], lambda item: manager.execute_tool_async(item.name, item.arguments)
    )
    assert result.status == "error"
    assert result.structured_output["timed_out"]
    assert result.structured_output["elapsed_seconds"] > 0
    assert "timeout phase: load" in result.output
    assert "title: Example" in result.output and "browser_page_info" in result.output
    assert "operation timeout: 8" in result.output


@pytest.mark.parametrize("bad", [0, -1, True, "5", float("nan"), float("inf")])
def test_invalid_limits_do_not_launch_workers(
    fake: BrowserHarnessAdapter, tmp_path: Path, bad: Any
) -> None:
    assert fake.open_tab(_URL, timeout=bad)["status"] == "error"
    assert fake.open_tab(_URL, operation_timeout=bad)["status"] == "error"
    assert not _events(tmp_path)


def test_oversized_output_cannot_hold_the_lock(fake: BrowserHarnessAdapter) -> None:
    fake.config["behavior"] = "flood"
    result = fake.open_tab(_URL, operation_timeout=4)
    assert result["status"] == "error"
    assert result["error"] == "Browser helper failed"
    assert len(json.dumps(result)) < 1024
    assert browser_harness_tools._HELPERS_LOCK.acquire(timeout=1)
    browser_harness_tools._HELPERS_LOCK.release()


def test_reused_launcher_pid_is_never_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: seen.append(pid), raising=False)
    browser_open._stop_process_group(SimpleNamespace(pid=23, returncode=0))
    assert not seen


def test_successful_startup_leaves_only_the_daemon_for_followup(
    fake: BrowserHarnessAdapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.config["behavior"] = "daemon"
    monkeypatch.setenv("BU_NAME", "previous-session")
    monkeypatch.delenv("BU_CDP_WS", raising=False)
    try:
        result = fake.open_tab(_URL, timeout=6)
        assert result["status"] == "completed"
        daemon = next(e["child"] for e in _events(tmp_path) if e["event"] == "daemon")
        deadline = time.monotonic() + 3
        while not (tmp_path / "alive").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (tmp_path / "alive").exists() and _alive(daemon)

        def followup(env: dict[str, str]) -> tuple[Any, Any]:
            os.environ.update(env)
            return SimpleNamespace(
                ensure_daemon=lambda **kwargs: None
            ), SimpleNamespace(
                page_info=lambda: {
                    "url": f"https://{os.environ['BU_NAME']}.example.test/"
                }
            )

        monkeypatch.setattr(fake, "_load_modules", followup)
        assert fake.page_info()["page_info"]["url"] == result["page_info"]["url"]
        assert os.environ["BU_NAME"] == "previous-session"
        assert "BU_CDP_WS" not in os.environ
    finally:
        (tmp_path / "release").touch()
    deadline = time.monotonic() + 3
    while _alive(daemon) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not _alive(daemon)


def test_missed_load_event_check_and_tool_guidance(fake: BrowserHarnessAdapter) -> None:
    fake.config["behavior"] = "ready"
    result = fake.open_tab(_URL, timeout=8)
    assert result["loaded"] and result["ready_state"] == "complete"
    assert result["status"] == "completed"
    schema = next(
        item
        for item in build_builtin_tool_schemas()
        if item["name"] == "browser_open_tab"
    )
    assert "operation_timeout" in schema["input_schema"]["properties"]
    assert "browser_page_info" in schema["description"]
