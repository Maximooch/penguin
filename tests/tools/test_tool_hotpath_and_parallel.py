"""Deterministic tests for Penguin's five tool-use hot-path improvements.

Covers:
1. Cached ``ToolManager.get_tool_runtime_metadata()``, bounded INFO previews,
   and background ``schedule_search_indexing()``.
2. Per-model ``parallel_tool_calls`` allowlist in ``llm/runtime.py`` +
   concurrent read-only/disjoint-write waves via ``ResourceArbiter``.
3. ``L0FatalReflex`` + ``run_watched_process`` on real ``ProcessRuntime`` jobs.
4. Output-as-handle (``read_ref``) registration during truncation and slice/grep
   retrieval via ``ToolOutputHandleStore`` and ``ToolManager``.
5. Dedicated bounded ``ThreadPoolExecutor`` in ``async_dispatch.py``.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from typing import Any

import pytest

from penguin.llm.model_config import ModelConfig
from penguin.llm.runtime import (
    execute_pending_tool_calls,
    model_supports_parallel_tool_calls,
    prepare_native_tool_kwargs,
)
from penguin.tools.arbiter import (
    ResourceArbiter,
    ToolConcurrencyClass,
    classify_tool_concurrency,
    execute_tool_calls_concurrent,
    is_read_only_shell_command,
)
from penguin.tools.async_dispatch import get_sync_tool_executor
from penguin.tools.output_handles import ToolOutputHandleStore, read_ref
from penguin.tools.process_runtime import ProcessRuntime
from penguin.tools.process_watchdog import L0FatalReflex, run_watched_process
from penguin.tools.runtime import ToolCall, prepare_model_visible_tool_output
from penguin.tools.tool_manager import ToolManager


def test_dedicated_sync_tool_thread_pool_uses_penguin_prefix() -> None:
    executor = get_sync_tool_executor()
    thread_name = executor.submit(lambda: threading.current_thread().name).result(
        timeout=5
    )
    assert thread_name.startswith("penguin-tool")


def test_runtime_metadata_cache_avoids_rescanning_schemas() -> None:
    tm = ToolManager.__new__(ToolManager)
    tm._tool_aliases = {}
    tm.tools = [
        {"name": "read_file", "x-penguin-permissions": {"operations": ["read"]}}
    ]
    calls = 0

    def _fake_visible() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return list(tm.tools)

    tm.get_model_visible_tools = _fake_visible  # type: ignore[method-assign]

    first = tm.get_tool_runtime_metadata("read_file")
    second = tm.get_tool_runtime_metadata("read_file")
    assert first == second
    assert calls == 1

    # Adding a tool invalidates cache automatically.
    tm.tools.append(
        {"name": "read_ref", "x-penguin-permissions": {"operations": ["read"]}}
    )
    tm.get_tool_runtime_metadata("read_ref")
    assert calls == 2


def test_background_search_indexing_does_not_block_caller() -> None:
    tm = ToolManager.__new__(ToolManager)
    indexed = threading.Event()
    recorded: list[dict[str, Any]] = []

    def _slow_index(msg: dict[str, Any]) -> None:
        time.sleep(0.08)
        recorded.append(msg)
        if len(recorded) >= 2:
            indexed.set()

    tm.add_message_to_search = _slow_index  # type: ignore[method-assign]

    t0 = time.perf_counter()
    tm.schedule_search_indexing("read_file", "x" * 500)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0
    assert indexed.wait(timeout=2.0)
    assert len(recorded) == 2


def test_parallel_tool_calls_allowlist_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_PARALLEL_TOOLS", raising=False)
    monkeypatch.delenv("PENGUIN_PARALLEL_TOOL_CALLS", raising=False)

    assert (
        model_supports_parallel_tool_calls(
            ModelConfig(model="anthropic/claude-opus-4-8", provider="openrouter")
        )
        is True
    )
    assert (
        model_supports_parallel_tool_calls(
            ModelConfig(model="deepseek/deepseek-chat", provider="openrouter")
        )
        is True
    )
    assert (
        model_supports_parallel_tool_calls(
            ModelConfig(model="unknown/legacy-tiny-v0", provider="openrouter")
        )
        is False
    )

    monkeypatch.setenv("PENGUIN_PARALLEL_TOOLS", "0")
    assert (
        model_supports_parallel_tool_calls(
            ModelConfig(model="anthropic/claude-opus-4-8", provider="openrouter")
        )
        is False
    )

    monkeypatch.setenv("PENGUIN_PARALLEL_TOOLS", "8")
    cfg = ModelConfig(
        model="deepseek/deepseek-chat",
        provider="openrouter",
        client_preference="openrouter",
        native_tools=True,
    )
    fake_tm = type(
        "FakeTM",
        (),
        {
            "get_responses_tools": lambda self, include_web_search=False: [
                {
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "description": "read",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ]
        },
    )()
    kwargs = prepare_native_tool_kwargs(cfg, fake_tm)
    assert kwargs["parallel_tool_calls"] is True


@pytest.mark.asyncio
async def test_execute_pending_tool_calls_runs_read_wave_concurrently_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_PARALLEL_TOOLS", "8")

    class _Handler:
        def get_and_clear_pending_tool_calls(self) -> list[dict[str, Any]]:
            return [
                {
                    "call_id": f"c{i}",
                    "name": "read_file",
                    "arguments": json.dumps({"path": f"f{i}.py"}),
                }
                for i in range(4)
            ]

    class _Client:
        client_handler = _Handler()
        model_config = type(
            "MC", (), {"provider": "openrouter", "model": "deepseek-chat"}
        )()

    class _TM:
        async def execute_tool(
            self, name: str, args: dict[str, Any], **_kw: Any
        ) -> str:
            await asyncio.sleep(0.05)
            return f"ok:{args['path']}"

    t0 = time.perf_counter()
    results = await execute_pending_tool_calls(
        api_client=_Client(),
        tool_manager=_TM(),
        persist_action_result=lambda _r, _m: None,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert [r["tool_call_id"] for r in results] == ["c0", "c1", "c2", "c3"]
    # 4 * 50ms = 200ms serial; concurrent read wave should complete ~50-110ms.
    assert elapsed_ms < 150.0


@pytest.mark.asyncio
async def test_arbiter_serializes_same_file_writes_and_parallelizes_disjoint() -> None:
    arbiter = ResourceArbiter()

    async def _exec(call: ToolCall) -> str:
        await asyncio.sleep(0.03)
        return call.id

    calls = [
        ToolCall(id="1", name="patch_file", arguments={"path": "a.py"}, source="test"),
        ToolCall(id="2", name="patch_file", arguments={"path": "b.py"}, source="test"),
        ToolCall(id="3", name="patch_file", arguments={"path": "a.py"}, source="test"),
    ]
    res = await execute_tool_calls_concurrent(calls, _exec, arbiter=arbiter)
    assert [r.call_id for r in res] == ["1", "2", "3"]
    assert arbiter.metrics.write_conflicts >= 1
    assert arbiter.metrics.peak_concurrent >= 2


@pytest.mark.asyncio
async def test_l0_fatal_reflex_kills_real_doomed_subprocess_fast() -> None:
    assert L0FatalReflex().evaluate("SyntaxError: invalid syntax").choice == "abort"
    runtime = ProcessRuntime()
    try:
        py = sys.executable
        cmd = (
            f'"{py}" -u -c '
            "\"import time; print('ModuleNotFoundError: No module named nope', flush=True); "
            'time.sleep(1.5)"'
        )
        outcome = await run_watched_process(
            runtime, cmd, poll_interval_ms=20, enable_watchdog=True
        )
        assert outcome.aborted_by_watchdog is True
        assert outcome.decision is not None
        assert outcome.decision.tier == "L0"
        assert outcome.wall_clock_ms < 800.0
    finally:
        runtime.cleanup()


def test_oversized_tool_output_registers_read_ref_handle_and_supports_slice_and_grep() -> (
    None
):
    lines = [
        f"line {i}: {'ERROR_MARKER' if i == 150 else 'normal payload'}"
        for i in range(300)
    ]
    big_output = "\n".join(lines)

    view = prepare_model_visible_tool_output(
        big_output, max_chars=400, artifact_id="big_grep_test"
    )
    assert view.truncated is True
    assert view.artifact_id is not None
    assert f"ref_id={view.artifact_id}" in view.model_output
    assert "read_ref(" in view.model_output

    sliced = read_ref(view.artifact_id, offset=0, limit=120)
    assert sliced["mode"] == "slice"
    assert sliced["has_more"] is True
    assert "line 0:" in sliced["content"]

    grepped = read_ref(view.artifact_id, grep="ERROR_MARKER")
    assert grepped["mode"] == "grep"
    assert grepped["matched_lines"] == 1
    assert "151: line 150: ERROR_MARKER" in grepped["content"]

    # Standalone store LRU eviction and missing handle handling.
    store = ToolOutputHandleStore(max_entries=16)
    missing = store.read_ref("does-not-exist")
    assert "error" in missing


def test_l0_read_only_shell_classifier_and_parallel_execute_command() -> None:
    read_only_cmds = [
        "pwd; ls -A | head -90; git status --short --branch | head -20",
        "git ls-files | cut -d/ -f1 | sort | uniq -c | sort -nr | head -20",
        "rg -n 'execute_command|process_poll' penguin/tools/tool_manager.py | head -25; wc -l penguin/core.py",
        "find penguin -name '*.py' | head -20",
        "head -n 20 AGENTS.md",
    ]
    for cmd in read_only_cmds:
        assert is_read_only_shell_command(cmd) is True, cmd
        tier, _ = classify_tool_concurrency("execute_command", {"command": cmd})
        assert tier == ToolConcurrencyClass.READ_ONLY

    mutating_cmds = [
        "echo hi > out.txt",
        "rm -f temp.txt",
        "pytest -q",
        "git commit -m 'test'",
        "find . -name '*.tmp' -delete",
        "sed -i 's/a/b/' file.py",
        "echo $(rm -f x)",
        "ls && touch newfile",
    ]
    for cmd in mutating_cmds:
        assert is_read_only_shell_command(cmd) is False, cmd
        tier, _ = classify_tool_concurrency("execute_command", {"command": cmd})
        assert tier == ToolConcurrencyClass.EXCLUSIVE_BODY


@pytest.mark.asyncio
async def test_process_runtime_truncation_exposes_read_ref_handle() -> None:
    runtime = ProcessRuntime()
    py = sys.executable
    try:
        cmd = (
            f'"{py}" -u -c '
            '"for i in range(200): print(f\'LINE_{i}: payload data for truncation test\', flush=True)"'
        )
        started = runtime.start(cmd)
        pid = started["process_id"]
        snapshot = runtime.poll(pid, since_sequence=0, max_chars=250, wait_ms=3000, wait_for_exit=True)
        assert snapshot["truncated"] is True
        assert snapshot["ref_id"].startswith("process_")
        assert snapshot["ref_id"] != snapshot["log_path"]
        assert "error" in read_ref(snapshot["log_path"])
        assert "read_ref(" in snapshot["result"]

        # Retrieve omitted line directly via read_ref without rerunning the command.
        found = read_ref(snapshot["ref_id"], grep="LINE_15:")
        assert found["mode"] == "grep"
        assert found["matched_lines"] == 1
        assert "LINE_15:" in found["content"]
    finally:
        runtime.cleanup()


@pytest.mark.asyncio
async def test_tool_only_turns_do_not_mutate_earlier_assistant_prefix_cache() -> None:
    from penguin.engine import Engine
    from penguin.system.context_epoch import ContextEpoch
    from penguin.system.conversation import ConversationSystem
    from penguin.system.request_prefix import RequestPrefix
    from penguin.system.state import MessageCategory

    conv = ConversationSystem()
    conv.session.messages.clear()
    conv.add_message("system", "You are Penguin.", category=MessageCategory.SYSTEM)
    conv.add_message("user", "Explore the repo.", category=MessageCategory.DIALOG)
    # Turn 1: assistant spoke + called a tool.
    conv.add_message("assistant", "Exploring now.", category=MessageCategory.DIALOG)
    conv.add_action_result(
        "execute_command", "ls output", tool_call_id="c1", tool_arguments='{"command":"ls"}'
    )

    epoch = ContextEpoch()
    prefix = RequestPrefix()
    s1 = epoch.select(conv.session, None)
    d1 = prefix.compare([{"role": m.role, "content": m.content, "meta": m.metadata} for m in s1.messages], None)
    assert epoch.generation == 1
    assert d1["first_changed_item"] is None

    # Turn 2: silent tool-only turn via Engine._handle_responses_tool_calls.
    class _FakeHandler:
        def __init__(self) -> None:
            self._calls = [{"call_id": "c2", "name": "read_file", "arguments": '{"path":"a.py"}'}]

        def has_pending_tool_call(self) -> bool:
            return bool(self._calls)

        def get_and_clear_pending_tool_calls(self) -> list[dict[str, Any]]:
            out = list(self._calls)
            self._calls.clear()
            return out

    class _FakeClient:
        client_handler = _FakeHandler()
        model_config = type("MC", (), {"provider": "openai", "model": "gpt-6.3-astra"})()

    class _FakeTM:
        async def execute_tool(self, name: str, args: dict[str, Any], **_kw: Any) -> str:
            return "file content"

    class _FakeCM:
        conversation = conv
        core = None

        def add_action_result(self, **kwargs: Any) -> Any:
            return conv.add_action_result(**kwargs)

    eng = Engine.__new__(Engine)
    eng._persist_tool_call_record = lambda *a, **kw: None  # type: ignore[method-assign]
    eng._persist_tool_result_record = lambda *a, **kw: None  # type: ignore[method-assign]
    eng._emit_tool_event = lambda *a, **kw: asyncio.sleep(0)  # type: ignore[method-assign]
    eng._persist_tool_image_artifacts = lambda *a, **kw: None  # type: ignore[method-assign]
    eng._tool_execution_policy = lambda *a, **kw: None  # type: ignore[method-assign]

    await eng._handle_responses_tool_calls(_FakeClient(), _FakeTM(), _FakeCM())  # type: ignore[arg-type]

    s2 = epoch.select(conv.session, None)
    d2 = prefix.compare([{"role": m.role, "content": m.content, "meta": m.metadata} for m in s2.messages], None)
    assert epoch.generation == 1
    assert epoch.reason == "append"
    assert d2["first_changed_item"] is None
    assert d2["common_items"] == d1["current_items"]
    # Turn 1 assistant message kept only c1; Turn 2 empty assistant message owns c2.
    assert [tc["id"] for tc in conv.session.messages[2].metadata["tool_calls"]] == ["c1"]
    assert conv.session.messages[4].role == "assistant"
    assert [tc["id"] for tc in conv.session.messages[4].metadata["tool_calls"]] == ["c2"]


def test_arbiter_read_only_shell_allows_dev_null_redirects_and_read_only_sed() -> None:
    # Safe harmless stderr/stdout discard + dup redirects
    assert is_read_only_shell_command("grep -rn chokidar apps 2>/dev/null | head -20") is True
    assert is_read_only_shell_command("cat .nvmrc 2> /dev/null || echo MISSING") is True
    assert is_read_only_shell_command("git status 2>&1 | head -30") is True
    assert is_read_only_shell_command("ls apps >/dev/null") is True

    # Safe read-only sed line slicing & regex range printing
    assert is_read_only_shell_command("sed -n '80,120p' docs/workflows/development.md") is True
    assert (
        is_read_only_shell_command(
            "cd /repo && sed -n '/^| Module/,/^$/p' docs/backend/modules.md | head -40"
        )
        is True
    )
    assert is_read_only_shell_command("sed -nE -e '1,10p' -e '20,30p' README.md") is True

    # Mutating / unsafe redirects and sed flags/commands MUST remain exclusive_body
    assert is_read_only_shell_command("echo hi > out.txt") is False
    assert is_read_only_shell_command("echo hi >> /dev/null") is False
    assert is_read_only_shell_command("grep foo apps 2>/tmp/err.log") is False
    assert is_read_only_shell_command("grep foo apps 2>/dev/null/extra") is False
    assert is_read_only_shell_command("cat file2>/dev/null") is False
    assert is_read_only_shell_command("sed -i 's/a/b/' README.md") is False
    assert is_read_only_shell_command("sed -ni '1p' README.md") is False
    assert is_read_only_shell_command("sed '1,5w /tmp/pwn.txt' README.md") is False
    assert is_read_only_shell_command("sed '1e rm -rf /' README.md") is False
    assert is_read_only_shell_command("sed -f script.sed README.md") is False
    assert is_read_only_shell_command("sed 's/a/b/e' README.md") is False

    # Safe read-only git inspection subcommands
    assert is_read_only_shell_command("git ls-tree -r --name-only origin/main | grep -Ei docs") is True
    assert is_read_only_shell_command("git rev-list --left-right --count main...origin/main") is True
    assert is_read_only_shell_command("git merge-base --is-ancestor HEAD origin/main") is True
    assert is_read_only_shell_command("git cat-file -e origin/main:README.md") is True
    assert is_read_only_shell_command("git worktree list") is True
    assert is_read_only_shell_command("git remote -v") is True
    assert is_read_only_shell_command("git branch -a -vv") is True
    assert is_read_only_shell_command("git --version") is True

    # Mutating git commands MUST stay exclusive_body
    assert is_read_only_shell_command("git branch -D old-branch") is False
    assert is_read_only_shell_command("git branch new-branch") is False
    assert is_read_only_shell_command("git remote add upstream https://example.com/r.git") is False
    assert is_read_only_shell_command("git worktree add ../wt main") is False
    assert is_read_only_shell_command("git fetch origin --prune") is False
    assert is_read_only_shell_command("git checkout main") is False


def test_read_ref_not_retruncated_and_fanout_grep_matches_single_target() -> None:
    from penguin.tools.runtime import (
        tool_result_from_action_result,
        tool_result_with_model_output_policy,
    )

    # 1. read_ref output (16 KB) must NOT be re-truncated/re-wrapped by 8 KB policy!
    big_slice = "x" * 16_000
    raw_ref_res = tool_result_from_action_result(
        {
            "action": "read_ref",
            "handle": "call-orig",
            "offset": 0,
            "returned_chars": 16_000,
            "total_chars": 30_000,
            "has_more": True,
            "content": big_slice,
        },
        call_id="call-read-ref-1",
    )
    bounded_ref = tool_result_with_model_output_policy(raw_ref_res, max_chars=8_000)
    assert bounded_ref.truncated is False
    assert len(bounded_ref.output) > 16_000
    assert "Use read_ref(" not in bounded_ref.output

    # 2. elastic_fanout formats 1 line per target so read_ref(..., grep="t15") isolates t15!
    fanout_res = tool_result_from_action_result(
        {
            "action": "elastic_fanout",
            "status": "completed",
            "requested_targets": 20,
            "completed": 20,
            "synthesized": 20,
            "peak_cores": 16,
            "total_tool_calls": 40,
            "wall_ms": 4200.0,
            "effective_aps": 14.2,
            "e_core_cost_usd": 0.005,
            "total_tokens_in": 20000,
            "total_tokens_out": 5000,
            "results": [
                {
                    "core_id": f"E{i}",
                    "target_id": f"t{i}",
                    "status": "completed",
                    "synthesized": True,
                    "handles": [f"fanout-t{i}-abc"],
                    "summary": f"- finding line 1 for t{i}\n- finding line 2 for t{i} " + ("z" * 600),
                }
                for i in range(1, 21)
            ],
        },
        call_id="call-fanout-big",
    )
    bounded_fanout = tool_result_with_model_output_policy(fanout_res, max_chars=8_000)
    assert bounded_fanout.truncated is True
    # Grep the stored handle specifically for t15 -> returns ONLY t15's complete line!
    grepped = read_ref("call-fanout-big", grep="t15")
    assert grepped["matched_lines"] == 1
    assert "[E15 | t15 | completed | synth | ref=fanout-t15-abc]" in grepped["content"]
    assert "finding line 2 for t15" in grepped["content"]
    assert "t14" not in grepped["content"]


def test_core_and_phase_b_tools_permitted_under_request_policy_and_relaxed_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.engine import Engine
    from penguin.security.permission_engine import PermissionEnforcer, PermissionResult
    from penguin.security.tool_permissions import check_tool_permission

    enforcer = PermissionEnforcer()
    req_ctx = {
        "permission_mode": "workspace",
        "approval_policy": {"default": "allow"},
    }
    ro_ctx = {
        "permission_mode": "read_only",
        "approval_policy": {"default": "allow"},
    }

    for tool_name in (
        "select_tests",
        "finish_task",
        "finish_response",
        "read_ref",
        "tool_search",
        "elastic_fanout",
        "run_tool_dag",
    ):
        res_ws, reason_ws = check_tool_permission(tool_name, {}, enforcer, req_ctx)
        assert res_ws != PermissionResult.DENY, f"{tool_name} denied in workspace: {reason_ws}"
        res_ro, reason_ro = check_tool_permission(tool_name, {}, enforcer, ro_ctx)
        assert res_ro != PermissionResult.DENY, f"{tool_name} denied in read_only: {reason_ro}"

    # Mutating speculative patch commit MUST still be denied in read_only mode!
    res_patch_ro, _ = check_tool_permission(
        "apply_speculative_patch", {"action": "commit", "patch_id": "p1"}, enforcer, ro_ctx
    )
    assert res_patch_ro == PermissionResult.DENY

    # Verify relaxed truncation caps (24k under core/elastic, 32k default)
    eng = Engine.__new__(Engine)
    monkeypatch.delenv("PENGUIN_TOOL_OUTPUT_MAX_CHARS", raising=False)
    monkeypatch.setenv("PENGUIN_ELASTIC_CORES", "true")
    assert eng._resolve_tool_output_max_chars() == 24_000
    monkeypatch.setenv("PENGUIN_ELASTIC_CORES", "false")
    monkeypatch.setenv("PENGUIN_TOOL_PROFILE", "full")
    assert eng._resolve_tool_output_max_chars() == 32_000
