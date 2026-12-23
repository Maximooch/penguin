"""Deterministic tests for Phase B3 Elastic Read Fan-Out & 16-32 core surge waves."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from penguin.core_runtime.elastic_cores import (
    clear_session_blackboard,
    get_session_blackboard,
)
from penguin.core_runtime.elastic_fanout import (
    ElasticFanoutExecutor,
    FanoutTarget,
)
from penguin.core_runtime.elastic_governor import (
    ElasticRuntimeConfig,
    clear_session_governor,
)


@pytest.mark.asyncio
async def test_balanced_3way_fanout_runs_parallel_and_publishes_blackboard() -> None:
    sid = "b3-balanced-3way"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    events: list[tuple[str, dict[str, Any]]] = []

    def _capture(ev: str, payload: dict[str, Any]) -> None:
        events.append((ev, payload))

    async def _fake_read(tool_name: str, args: dict[str, Any]) -> str:
        await asyncio.sleep(0.03)
        return f"content of {tool_name}:{args.get('path', '')}"

    async def _fake_llm(prompt: str) -> tuple[str, float, int, int]:
        await asyncio.sleep(0.02)
        return f"- Summary for prompt len={len(prompt)}", 0.0002, 60, 20

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True, budget_mode="balanced", max_parallel_llm_cores=3
    )
    executor = ElasticFanoutExecutor(
        session_id=sid,
        elastic_config=cfg,
        llm_fn=_fake_llm,
        emit_event=_capture,
    )
    targets = [
        FanoutTarget(id="api", goal="Map API routes", paths=("apps/api.py",)),
        FanoutTarget(id="events", goal="Map runtime events", paths=("pkg/events.py",)),
        FanoutTarget(id="tests", goal="Map test layout", paths=("tests/e2e.py",)),
    ]

    report = await executor.run_wave(targets, _fake_read)
    assert report.status == "completed"
    assert report.completed == 3
    assert report.failed == 0
    assert report.peak_cores == 3
    assert report.total_tool_calls == 3
    assert report.wall_ms < 250.0  # parallelized (~50ms vs ~150ms serial)
    assert report.effective_aps > 20.0
    assert executor.governor.snapshot()["in_flight_cores"] == 0

    # Verify Breathing Wave lifecycle events fired (started -> updated -> completed)
    ev_names = [e for e, _ in events]
    assert "elastic.wave.started" in ev_names
    assert "elastic.wave.completed" in ev_names

    # Verify Blackboard holds verified ref handles + E-core summaries for C0 tail delta
    delta = await get_session_blackboard(sid).consume_tail_delta_for_prompt(
        "C0", max_chars=2000
    )
    assert "fanout:api" in delta
    assert "fanout:events" in delta

    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_ev_max_surge_wave_scales_to_32_cores_and_back_to_1() -> None:
    sid = "b3-surge-32"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    async def _fake_read(tool_name: str, args: dict[str, Any]) -> str:
        await asyncio.sleep(0.04)
        return f"module:{args.get('path')}"

    async def _fake_llm(_prompt: str) -> tuple[str, float, int, int]:
        await asyncio.sleep(0.02)
        return "- ok", 0.0001, 40, 10

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        budget_mode="ev_max",
        max_parallel_llm_cores=32,
    )
    executor = ElasticFanoutExecutor(
        session_id=sid,
        elastic_config=cfg,
        llm_fn=_fake_llm,
    )
    targets = [
        FanoutTarget(
            id=f"m{i}",
            goal=f"Audit module {i}",
            paths=(f"src/mod_{i}.py",),
        )
        for i in range(32)
    ]

    report = await executor.run_wave(targets, _fake_read)
    assert report.status == "completed"
    assert report.completed == 32
    assert report.failed == 0
    assert report.permitted_concurrency == 32
    assert report.peak_cores == 32
    assert report.total_tool_calls == 32
    # 32 concurrent ~60ms cores finish far faster than 32*60ms=1920ms serial
    assert report.wall_ms < 600.0
    assert report.effective_aps > 80.0
    # Scaled cleanly back down to 0 in-flight E-cores
    snap = executor.governor.snapshot()
    assert snap["in_flight_cores"] == 0
    assert snap["peak_surge_cores"] == 32

    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_fanout_hard_blocks_mutating_tools_and_isolates_faults() -> None:
    sid = "b3-safety-and-faults"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    executed: list[str] = []
    rate_limit_attempts = 0

    async def _fake_read(tool_name: str, args: dict[str, Any]) -> str:
        executed.append(tool_name)
        if args.get("path") == "boom.py":
            raise RuntimeError("disk_read_failure")
        return f"ok:{args.get('path')}"

    async def _flaky_llm(prompt: str) -> tuple[str, float, int, int]:
        nonlocal rate_limit_attempts
        if "retry.py" in prompt and rate_limit_attempts == 0:
            rate_limit_attempts += 1
            raise RuntimeError("HTTP 429 rate limit exceeded")
        return "- synthesized", 0.0001, 30, 10

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        budget_mode="ev_max",
        max_parallel_llm_cores=8,
    )
    executor = ElasticFanoutExecutor(
        session_id=sid,
        elastic_config=cfg,
        llm_fn=_flaky_llm,
    )
    targets = [
        # Non-read-only tool MUST be blocked before execution!
        FanoutTarget(
            id="evil",
            goal="Try shell mutation",
            reads=(("execute_command", {"command": "rm -rf /"}),),
        ),
        # Transient 429 must retry and succeed
        FanoutTarget(id="retry", goal="Read retry file", paths=("retry.py",)),
        # Read error must isolate and not kill sibling cores
        FanoutTarget(id="boom", goal="Read broken file", paths=("boom.py",)),
    ]

    report = await executor.run_wave(targets, _fake_read)
    by_id = {r.target_id: r for r in report.results}
    assert "execute_command" not in executed
    assert by_id["evil"].status == "blocked_non_read_only"
    assert by_id["retry"].status == "completed"
    assert rate_limit_attempts == 1
    assert by_id["boom"].status == "error"
    assert report.status == "partial"
    assert report.completed == 1
    assert report.failed == 2

    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_fanout_tool_spec_bridges_session_elastic_emitter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.core_runtime.elastic_cores import (
        clear_session_elastic_emitter,
        set_session_elastic_emitter,
    )
    from penguin.core_runtime.elastic_fanout import build_elastic_fanout_spec

    sid = "b3-sse-bridge"
    clear_session_blackboard(sid)
    clear_session_governor(sid)
    clear_session_elastic_emitter(sid)
    monkeypatch.setenv("PENGUIN_ELASTIC_LLM_CORES", "true")

    captured: list[tuple[str, dict[str, Any]]] = []

    async def _ui_emit(ev: str, payload: dict[str, Any]) -> None:
        captured.append((ev, payload))

    set_session_elastic_emitter(sid, _ui_emit)

    async def _fake_ecore_llm(prompt: str, **_kwargs: Any) -> tuple[str, float, int, int]:
        return "- summary ok", 0.0001, 50, 20

    monkeypatch.setattr(
        "penguin.core_runtime.elastic_fanout.default_ecore_llm_call",
        _fake_ecore_llm,
    )

    class _FakeToolManager:
        config = None

        def execute_tool(
            self, tool_name: str, tool_args: dict[str, Any], context: dict[str, Any]
        ) -> str:
            return f"read:{tool_name}:{tool_args.get('path')}"

        def _execute_async_tool(self, coro: Any) -> Any:
            # Simulate worker-thread event loop (separate from main_loop!)
            return asyncio.run(coro)

    spec = build_elastic_fanout_spec(_FakeToolManager())
    result = await asyncio.to_thread(
        spec.handler,
        {
            "targets": [
                {"id": "t1", "goal": "Inspect api", "paths": ["api.py"]},
                {"id": "t2", "goal": "Inspect cli", "paths": ["cli.py"]},
            ]
        },
        {"session_id": sid},
    )
    # Give main loop a tick to drain scheduled run_coroutine_threadsafe callbacks
    await asyncio.sleep(0.05)

    assert result["status"] == "completed"
    assert result["completed"] == 2
    ev_names = [e for e, _ in captured]
    assert "elastic.wave.started" in ev_names
    assert "elastic.wave.completed" in ev_names
    core_ids = {
        p["core_id"]
        for e, p in captured
        if e == "elastic.core.updated" and "core_id" in p
    }
    assert "E1" in core_ids and "E2" in core_ids

    clear_session_elastic_emitter(sid)
    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_fanout_synthesizes_with_fast_model_when_primary_config_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro for live bug: tool_manager.config is a dict so primary_model_config=None,
    yet PENGUIN_ELASTIC_FAST_MODEL is configured -> L2 synthesis MUST still run."""
    sid = "b3-fast-model-synth"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    captured_prompts: list[str] = []

    async def _fake_default_ecore(prompt: str, **kwargs: Any) -> tuple[str, float, int, int]:
        captured_prompts.append(prompt)
        assert kwargs.get("timeout_seconds", 0) >= 20.0
        return "- `src/app.py:2`: verified null-check missing", 0.00025, 420, 65

    monkeypatch.setattr(
        "penguin.core_runtime.elastic_fanout.default_ecore_llm_call",
        _fake_default_ecore,
    )

    async def _fake_read(tool_name: str, args: dict[str, Any]) -> str:
        return "line one\nline two\nline three"

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        fast_model="deepseek/deepseek-v4.1-flash-1214",
        budget_mode="ev_max",
        max_parallel_llm_cores=16,
    )
    executor = ElasticFanoutExecutor(
        session_id=sid,
        elastic_config=cfg,
        primary_model_config=None,  # simulates dict tool_manager.config
        llm_fn=None,  # exercises real default_ecore_llm_call gate!
    )
    long_goal = "Audit src/app.py thoroughly " + ("x" * 200)
    report = await executor.run_wave(
        [FanoutTarget(id="app", goal=long_goal, paths=("src/app.py",))],
        _fake_read,
    )

    assert len(captured_prompts) == 1
    assert "path=src/app.py" in captured_prompts[0]
    assert "1: line one" in captured_prompts[0]
    assert "2: line two" in captured_prompts[0]
    assert report.status == "completed"
    assert report.synthesized_count == 1
    assert report.total_tokens_in == 420
    assert report.total_tokens_out == 65
    assert report.e_core_cost_usd == pytest.approx(0.00025)
    assert report.results[0].synthesized is True
    assert "src/app.py:2" in report.results[0].summary
    d = report.to_dict()
    assert d["synthesized"] == 1
    assert d["total_tokens_in"] == 420
    assert len(d["results"][0]["goal"]) <= 120

    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_fanout_auto_routes_directory_paths_to_list_files(
    tmp_path: Any,
) -> None:
    """Passing directories in `paths` auto-routes to `list_files` (both via
    workspace_root is_dir() check and via fallback if read_file rejects a dir)."""
    sid = "b3-dir-autoroute"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    mod_dir = tmp_path / "apps" / "web-legacy"
    mod_dir.mkdir(parents=True)
    (mod_dir / "package.json").write_text('{"name":"web-legacy"}', encoding="utf-8")

    dispatched: list[tuple[str, dict[str, Any]]] = []

    async def _fake_read(tool_name: str, args: dict[str, Any]) -> str:
        dispatched.append((tool_name, dict(args)))
        if tool_name == "read_file" and args.get("path") == "virtual-dir":
            return "Error: Not a file: virtual-dir"
        if tool_name == "list_files":
            return f"listing({args.get('path')}): package.json, README.md"
        return "file contents"

    async def _fake_llm(prompt: str) -> tuple[str, float, int, int]:
        assert "list_files" in prompt
        assert "package.json" in prompt
        return "- verified directory listing", 0.0001, 80, 20

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True, budget_mode="ev_max", max_parallel_llm_cores=4
    )
    executor = ElasticFanoutExecutor(
        session_id=sid,
        elastic_config=cfg,
        llm_fn=_fake_llm,
        workspace_root=tmp_path,
    )
    report = await executor.run_wave(
        [
            FanoutTarget(id="real-dir", goal="Inspect web-legacy", paths=("apps/web-legacy",)),
            FanoutTarget(id="fallback-dir", goal="Inspect virtual-dir", paths=("virtual-dir",)),
        ],
        _fake_read,
    )

    assert report.status == "completed"
    assert report.completed == 2
    assert report.synthesized_count == 2
    # real-dir routed directly to list_files + auto-peeked existing package.json!
    assert ("list_files", {"path": "apps/web-legacy"}) in dispatched
    assert ("read_file", {"path": "apps/web-legacy"}) not in dispatched
    assert ("read_file", {"path": "apps/web-legacy/package.json"}) in dispatched
    # virtual-dir fell back from read_file -> list_files automatically
    assert ("read_file", {"path": "virtual-dir"}) in dispatched
    assert ("list_files", {"path": "virtual-dir"}) in dispatched

    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_fanout_allows_read_only_git_shell_and_hard_blocks_mutations() -> None:
    """Option B: provably read-only execute_command (e.g. git status/branch/worktree list)
    runs in parallel across E-cores, while mutating or arbitrary shell commands are blocked."""
    sid = "b3-readonly-shell-gate"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    executed_cmds: list[str] = []

    async def _fake_read(tool_name: str, args: dict[str, Any]) -> str:
        if tool_name == "execute_command":
            executed_cmds.append(str(args.get("command") or ""))
            return "## main...origin/main [ahead 2]\n M src/app.py"
        return "ok"

    async def _fake_llm(prompt: str) -> tuple[str, float, int, int]:
        return "- branch=main, ahead 2, 1 dirty file", 0.0001, 60, 20

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True, budget_mode="ev_max", max_parallel_llm_cores=8
    )
    executor = ElasticFanoutExecutor(
        session_id=sid, elastic_config=cfg, llm_fn=_fake_llm
    )
    targets = [
        FanoutTarget(
            id="git-ok",
            goal="Inspect git branch and dirty state",
            reads=(
                (
                    "execute_command",
                    {"command": "git -C repo status --short && git -C repo branch -a -vv"},
                ),
                ("execute_command", {"command": "git -C repo worktree list"}),
            ),
        ),
        FanoutTarget(
            id="mut-git",
            goal="Try mutating git fetch",
            reads=(("execute_command", {"command": "git fetch origin --prune"}),),
        ),
        FanoutTarget(
            id="mut-redir",
            goal="Try shell file redirect",
            reads=(("execute_command", {"command": "echo pwn > /tmp/pwn.txt"}),),
        ),
        FanoutTarget(
            id="mut-python",
            goal="Try arbitrary python execution",
            reads=(("execute_command", {"command": "python3 -c 'print(1)'"}),),
        ),
    ]

    report = await executor.run_wave(targets, _fake_read)
    by_id = {r.target_id: r for r in report.results}
    assert by_id["git-ok"].status == "completed"
    assert by_id["git-ok"].synthesized is True
    assert len(executed_cmds) == 2
    assert by_id["mut-git"].status == "blocked_non_read_only"
    assert by_id["mut-redir"].status == "blocked_non_read_only"
    assert by_id["mut-python"].status == "blocked_non_read_only"
    assert report.completed == 1
    assert report.failed == 3

    clear_session_blackboard(sid)
    clear_session_governor(sid)
