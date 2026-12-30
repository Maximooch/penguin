"""Tests for ToolSpec registry, kernel sandbox, wave approvals, DAG tools, and L0 reflex cache."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from penguin.security.kernel_sandbox import (
    KernelSandboxConfig,
    build_bwrap_argv,
    build_seatbelt_profile,
    detect_kernel_sandbox_backend,
    wrap_shell_argv,
)
from penguin.telemetry.trace_v1 import TraceV1Record, TraceV1Sink
from penguin.tools.arbiter import (
    ResourceArbiter,
    ToolConcurrencyClass,
    execute_tool_calls_concurrent,
)
from penguin.tools.dag_executor import (
    DagStep,
    execute_tool_dag,
    resolve_promise_refs,
)
from penguin.tools.process_runtime import ProcessRuntime
from penguin.tools.process_tools import ProcessTools
from penguin.tools.reflex_cache import ReflexCache, mine_trace_v1_reflexes
from penguin.tools.runtime import ToolCall
from penguin.tools.spec_registry import ToolSpec, ToolSpecRegistry


def test_tool_spec_registry_and_tool_manager_declarative_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.security.permission_engine import Operation
    from penguin.security.tool_permissions import TOOL_OPERATION_MAP
    from penguin.tools.tool_manager import ToolManager

    called: list[dict[str, Any]] = []
    spec = ToolSpec(
        name="custom_ping",
        description="Ping test tool",
        input_schema={"type": "object", "properties": {"msg": {"type": "string"}}},
        handler=lambda args, ctx: (called.append(args) or {"result": f"pong:{args.get('msg', '')}"}),
        concurrency=ToolConcurrencyClass.READ_ONLY,
        mutates_state=False,
        requires_approval=False,
        parallel_safe=True,
        risk="low",
        profiles=frozenset({"full", "core"}),
        aliases=("ping_legacy",),
    )

    reg = ToolSpecRegistry([spec])
    assert reg.canonical_name("ping_legacy") == "custom_ping"
    assert reg.runtime_metadata("ping_legacy")["parallel_safe"] is True
    assert reg.dispatch("ping_legacy", {"msg": "hi"}, {}) == {"result": "pong:hi"}

    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    tm = ToolManager(config={}, log_error_func=lambda e, c: None, fast_startup=True)
    tm.register_tool_spec(spec)
    denied = tm.execute_tool("ping_legacy", {"msg": "denied"})
    assert json.loads(denied)["error"] == "permission_denied"
    assert called == [{"msg": "hi"}]
    monkeypatch.setitem(TOOL_OPERATION_MAP, "custom_ping", [Operation.MEMORY_READ])
    assert tm.execute_tool("ping_legacy", {"msg": "ok"}) == {"result": "pong:ok"}

    monkeypatch.setenv("PENGUIN_TOOL_PROFILE", "core")
    core_names = {t["name"] for t in tm.get_responses_tools(include_web_search=False)}
    assert "custom_ping" in core_names
    assert "run_tool_dag" in core_names


def test_kernel_sandbox_profiles_and_argv(tmp_path: Path) -> None:
    cfg = KernelSandboxConfig(
        mode="strict",
        workspace_root=tmp_path,
        allow_network=False,
    )
    sb = build_seatbelt_profile(cfg)
    assert '(deny file-write* (subpath "/"))' in sb
    escaped = json.dumps(str(tmp_path.resolve()), ensure_ascii=False)
    assert f"(allow file-write* (subpath {escaped}))" in sb
    assert "(deny network-outbound)" in sb

    bwrap = build_bwrap_argv(["bash", "-c", "echo hi"], cfg)
    assert bwrap[0] == "bwrap"
    assert "--unshare-net" in bwrap
    assert "--ro-bind" in bwrap

    wrapped, backend = wrap_shell_argv(["bash", "-c", "echo hi"], cfg, backend="bwrap")
    assert backend == "bwrap"
    assert wrapped[0] == "bwrap"


def test_kernel_sandbox_skips_nested_seatbelt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = KernelSandboxConfig(mode="workspace", workspace_root=tmp_path)
    monkeypatch.setenv("PENGUIN_IN_KERNEL_SANDBOX", "1")
    argv, backend = wrap_shell_argv(["bash", "-c", "echo hi"], cfg, backend="sandbox-exec")
    assert backend == "none"
    assert argv == ["bash", "-c", "echo hi"]


@pytest.mark.skipif(
    sys.platform != "darwin" or detect_kernel_sandbox_backend() != "sandbox-exec",
    reason="macOS sandbox-exec required for live kernel write confinement test",
)
def test_kernel_sandbox_blocks_writes_outside_workspace_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = Path.home() / f".penguin_sandbox_probe_{tmp_path.name}"
    if outside.exists():
        outside.unlink()

    monkeypatch.setenv("PENGUIN_KERNEL_SANDBOX", "workspace")
    runtime = ProcessRuntime(log_dir=tmp_path / "logs")
    tools = ProcessTools(runtime)
    ctx = {
        "session_id": "s_sb",
        "agent_id": "default",
        "directory": str(ws),
        "tool_call_id": "c_sb_1",
    }
    try:
        inside_res = tools.execute(
            "execute_command",
            {"command": "echo ok > inside.txt && cat inside.txt"},
            ctx,
        )
        assert inside_res["returncode"] == 0
        assert (ws / "inside.txt").read_text().strip() == "ok"

        outside_res = tools.execute(
            "execute_command",
            {"command": f"touch {outside}"},
            {**ctx, "tool_call_id": "c_sb_2"},
        )
        assert outside_res["returncode"] != 0
        assert not outside.exists()
    finally:
        if outside.exists():
            outside.unlink()
        tools.close()


@pytest.mark.asyncio
async def test_wave_batched_approval_defers_overlapping_gated_calls() -> None:
    executed: list[str] = []

    async def _exec(call: ToolCall) -> Any:
        executed.append(call.id)
        if call.id == "c1":
            return {
                "status": "requires_approval",
                "result": "Approval required for cmd1",
            }
        return {"status": "completed", "result": f"done:{call.id}"}

    calls = [
        ToolCall(id="c1", name="execute_command", arguments={"command": "rm -f a"}, source="responses"),
        ToolCall(id="c2", name="execute_command", arguments={"command": "rm -f b"}, source="responses"),
    ]
    results = await execute_tool_calls_concurrent(
        calls, _exec, arbiter=ResourceArbiter(), stop_on_approval=True
    )
    assert executed == ["c1"]
    assert len(results) == 1
    assert results[0].status == "requires_approval"
    assert (results[0].structured_output or {}).get("wave_deferred_calls") == [
        "execute_command"
    ]


@pytest.mark.asyncio
async def test_promise_pipelined_dag_parallel_waves_and_refs() -> None:
    resolved = resolve_promise_refs(
        {
            "path": "$ref:find.matches[0]",
            "banner": "first=$ref:raw.lines[1]",
        },
        {
            "find": {"matches": ["penguin/core.py"]},
            "raw": "line0\nline1\nline2",
        },
    )
    assert resolved == {"path": "penguin/core.py", "banner": "first=line1"}

    seen: list[tuple[str, dict[str, Any]]] = []

    async def _exec(name: str, args: dict[str, Any]) -> Any:
        seen.append((name, args))
        await asyncio.sleep(0.02)
        if name == "find_file":
            return {"matches": ["a.py", "b.py"]}
        if name == "read_file":
            return f"contents_of:{args['path']}"
        return "ok"

    steps = [
        DagStep(id="f", tool="find_file", args={"pattern": "*.py"}),
        DagStep(id="r1", tool="read_file", args={"path": "$ref:f.matches[0]"}),
        DagStep(id="r2", tool="read_file", args={"path": "$ref:f.matches[1]"}),
    ]
    report = await execute_tool_dag(steps, _exec)
    assert report.status == "completed"
    assert report.waves == 2
    assert report.results["r1"].wave == 2
    assert report.results["r2"].wave == 2
    assert report.results["r1"].output == "contents_of:a.py"
    assert report.results["r2"].output == "contents_of:b.py"

    # Cycle detection
    with pytest.raises(ValueError, match="Cycle detected"):
        await execute_tool_dag(
            [
                DagStep(id="a", tool="read_file", args={"x": "$ref:b"}),
                DagStep(id="b", tool="read_file", args={"x": "$ref:a"}),
            ],
            _exec,
        )


def test_reflex_cache_mines_trace_v1_patterns(tmp_path: Path) -> None:
    trace_file = tmp_path / "trace-v1.jsonl"
    sink = TraceV1Sink(path=trace_file)
    ts = 1000.0
    for i in range(4):
        sink.write(
            TraceV1Record(
                kind="tool_call",
                timestamp=ts + i * 10,
                session_id="s1",
                tool_name="grep_search",
                concurrency_class="read_only",
                exec_ms=15.0,
            )
        )
        sink.write(
            TraceV1Record(
                kind="tool_call",
                timestamp=ts + i * 10 + 1,
                session_id="s1",
                tool_name="read_file",
                concurrency_class="read_only",
                exec_ms=8.0,
            )
        )

    rules = mine_trace_v1_reflexes([trace_file], min_support=3, min_confidence=0.7)
    assert any(r.trigger_tool == "grep_search" and r.next_tool == "read_file" for r in rules)

    cache = ReflexCache(rules)
    suggestion = cache.suggest("grep_search", min_confidence=0.7, read_only_only=True)
    assert suggestion is not None
    assert suggestion.next_tool == "read_file"
    assert cache.stats.hits == 1
    assert cache.suggest("unknown_tool") is None
    assert cache.stats.misses == 1


@pytest.mark.asyncio
async def test_auto_title_disables_reasoning_and_raises_token_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.web.services import session_summary

    @dataclass
    class _FakeModelConfig:
        model: str = "deepseek/deepseek-v4.1-flash-1214"
        provider: str = "openrouter"
        reasoning_enabled: bool = True
        reasoning_effort: str | None = "medium"

    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, model_config: Any) -> None:
            captured["model_config"] = model_config

        async def get_response(self, **kwargs: Any) -> str:
            captured["kwargs"] = kwargs
            return "Explore Penguin Codebase"

    monkeypatch.setattr(
        session_summary, "_resolve_title_model_config", lambda *a, **kw: _FakeModelConfig()
    )
    monkeypatch.setattr(session_summary, "APIClient", _FakeClient)

    title = await session_summary._generate_title_with_model(
        core=object(),
        snippets=["explore this codebase"],
        provider_id="openrouter",
        model_id="deepseek/deepseek-v4.1-flash-1214",
    )
    assert title == "Explore Penguin Codebase"
    assert captured["model_config"].reasoning_enabled is False
    assert captured["kwargs"]["max_output_tokens"] == 256


@pytest.mark.asyncio
async def test_dag_structured_string_extraction_and_error_propagation() -> None:
    from penguin.tools.dag_executor import extract_structured_tool_fields

    ls_fields = extract_structured_tool_fields(
        "list_files",
        "Files in: /repo\n\npenguin/\nREADME.md\npyproject.toml\n",
    )
    assert ls_fields["files"] == ["README.md", "pyproject.toml"]
    assert ls_fields["dirs"] == ["penguin"]

    find_fields = extract_structured_tool_fields(
        "find_file",
        "Found 2 matches for '*.py' in: /repo\n\n  penguin/core.py (1234 bytes)\n  penguin/engine.py (5678 bytes)\n",
    )
    assert find_fields["matches"] == ["penguin/core.py", "penguin/engine.py"]

    grep_fields = extract_structured_tool_fields(
        "grep_search",
        [
            {
                "type": "text",
                "text": "File: penguin/engine.py\nContent: def run\nMatch: run",
            }
        ],
    )
    assert grep_fields["files"] == ["penguin/engine.py"]

    async def _exec(name: str, args: dict[str, Any]) -> Any:
        if name == "find_file":
            return "Found 1 matches for '*.py' in: /repo\n\n  penguin/core.py (100 bytes)\n"
        if name == "read_file":
            return f"read:{args['path']}"
        return {"error": "boom"}

    report = await execute_tool_dag(
        [
            DagStep(id="f", tool="find_file", args={"filename": "*.py"}),
            DagStep(id="r", tool="read_file", args={"path": "$ref:f.matches[0]"}),
        ],
        _exec,
    )
    assert report.status == "completed"
    assert report.results["r"].output == "read:penguin/core.py"

    err_report = await execute_tool_dag(
        [
            DagStep(id="bad", tool="unknown_tool", args={}),
            DagStep(id="after", tool="read_file", args={"path": "x"}, depends_on=("bad",)),
        ],
        _exec,
        stop_on_error=True,
    )
    assert err_report.status == "error"
    assert "after" not in err_report.results


def test_approval_payload_forwards_wave_deferred_calls_and_builtin_schemas() -> None:
    from penguin.tools.builtin_schemas import build_builtin_tool_schemas
    from penguin.web.services.approval_events import (
        approval_request_to_permission_payload,
    )

    payload = approval_request_to_permission_payload(
        {
            "id": "req_1",
            "session_id": "sess_1",
            "tool_name": "execute_command",
            "operation": "process.execute",
            "resource": "pytest",
            "reason": "Shell execution",
            "context": {
                "wave_deferred_calls": ["execute_command", "write_file"],
                "can_enable_full_access": True,
            },
        }
    )
    assert payload["metadata"]["wave_deferred_calls"] == [
        "execute_command",
        "write_file",
    ]
    assert len(build_builtin_tool_schemas()) >= 40


def test_l1_selective_test_picker_maps_changed_module_to_impacted_tests() -> None:
    from penguin.tools.test_selector import select_impacted_tests

    res = select_impacted_tests(
        Path(__file__).resolve().parents[2],
        changed_files=["penguin/security/kernel_sandbox.py"],
        max_tests=10,
    )
    assert "tests/tools/test_specs_sandbox_dag_reflex.py" in res.selected_tests
    assert res.total_test_files >= 100
    assert res.to_dict()["skipped_pct"] >= 90.0


def test_model_visible_output_renders_read_ref_and_structured_tools() -> None:
    from penguin.tools.runtime import tool_result_from_action_result

    rr = tool_result_from_action_result(
        {
            "action": "read_ref",
            "handle": "call-1",
            "offset": 100,
            "returned_chars": 12,
            "total_chars": 500,
            "has_more": True,
            "content": "hello slice!",
        }
    )
    assert "hello slice!" in rr.output
    assert "handle=call-1" in rr.output

    st = tool_result_from_action_result(
        {
            "action": "select_tests",
            "selected_tests": ["tests/test_a.py"],
            "recommended_command": "uv run pytest -q tests/test_a.py",
        }
    )
    assert "tests/test_a.py" in st.output



