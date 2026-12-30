"""Phase B3 Elastic Read Fan-Out: stateless ``1 -> N -> 1`` E-core surge waves.

Allows ``C0`` to scale horizontally across up to 32 interchangeable read-only
L2 E-cores for wide codebase exploration, parallel audits, or multi-module
verification without creating heavyweight persistent subagent sessions.

Safety invariants:
- Strictly read-only allowlist (``FANOUT_READ_ONLY_TOOLS``): mutating or shell
  tools are hard-rejected before dispatch.
- Every read call acquires ``ResourceArbiter`` (``READ_ONLY``).
- Concurrency is bounded by ``ElasticBudgetGovernor`` (default 3 in ``balanced``,
  16 in ``ev_max``, configurable up to 32 surge cores) and an
  ``asyncio.Semaphore`` with exponential backoff on transient ``429`` errors.
- Verified tool outputs/handles and labeled E-core summaries publish to
  ``SharedBlackboard`` and dissolve immediately when the wave completes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any, Optional
import uuid

from penguin.core_runtime.elastic_cores import (
    ElasticWaveTracker,
    get_session_blackboard,
    get_session_elastic_emitter,
)
from penguin.core_runtime.elastic_e_cores import (
    ECoreLLMCallable,
    default_ecore_llm_call,
)
from penguin.core_runtime.elastic_governor import (
    MAX_SURGE_CORES,
    ElasticBudgetGovernor,
    ElasticRuntimeConfig,
    get_session_governor,
    resolve_elastic_config,
)
from penguin.tools.arbiter import (
    ResourceArbiter,
    ToolConcurrencyClass,
    is_read_only_shell_command,
)
from penguin.tools.output_handles import get_default_output_handle_store

__all__ = [
    "ElasticFanoutExecutor",
    "FANOUT_READ_ONLY_TOOLS",
    "FanoutReport",
    "FanoutTarget",
    "FanoutTargetResult",
    "build_elastic_fanout_spec",
]

logger = logging.getLogger(__name__)

FANOUT_READ_ONLY_TOOLS = frozenset(
    {
        "read_file",
        "grep_search",
        "find_file",
        "list_files",
        "read_ref",
    }
)
_FANOUT_SHELL_TOOLS = frozenset({"execute_command", "bash", "run_command"})


def _is_allowed_fanout_read(tool_name: str, tool_args: Mapping[str, Any]) -> bool:
    """Return True iff ``(tool_name, tool_args)`` is provably read-only for fan-out."""
    if tool_name in FANOUT_READ_ONLY_TOOLS:
        return True
    if tool_name in _FANOUT_SHELL_TOOLS:
        cmd = str(tool_args.get("command") or tool_args.get("cmd") or "").strip()
        return bool(cmd and is_read_only_shell_command(cmd))
    return False

_MAX_READS_PER_TARGET = 4
_MAX_TARGETS_PER_WAVE = MAX_SURGE_CORES
_MAX_EXCERPT_CHARS_PER_READ = 4000
_MAX_SYNTHESIS_INPUT_CHARS = 16000
_MAX_SUMMARY_CHARS = 1200
_FANOUT_LLM_TIMEOUT_SECONDS = 25.0

ReadToolExecutor = Callable[[str, dict[str, Any]], Awaitable[Any]]

_SYNTHESIS_PROMPT = """You are an ephemeral read-only L2 E-core auditor in Penguin.
Analyze the verified read outputs below for the given goal.
Return concise, high-signal markdown bullets (<= 1100 chars total):
- Answer the goal directly with concrete findings, responsibilities, or defects.
- Cite exact `path:line` (from the numbered lines) and symbol names verified in the outputs.
- Never invent facts or line numbers; mark anything not visible in the excerpt as UNVERIFIED.

Goal: {goal}
Read Outputs:
{outputs}
"""


def _format_read_for_synthesis(
    tool_name: str,
    tool_args: dict[str, Any],
    ref_id: str,
    text: str,
) -> str:
    """Format one verified read output with path + 1-based line numbers for L2 synthesis."""
    path_label = str(tool_args.get("path") or tool_args.get("file_path") or "").strip()
    header = (
        f"[{tool_name} path={path_label} ref={ref_id}]"
        if path_label
        else f"[{tool_name} ref={ref_id}]"
    )
    excerpt = text[:_MAX_EXCERPT_CHARS_PER_READ]
    truncated_note = (
        f"\n... [truncated at {_MAX_EXCERPT_CHARS_PER_READ}/{len(text)} chars; full text in ref={ref_id}]"
        if len(text) > _MAX_EXCERPT_CHARS_PER_READ
        else ""
    )
    if tool_name == "read_file" and excerpt:
        numbered = "\n".join(
            f"{lineno}: {line}" for lineno, line in enumerate(excerpt.splitlines(), 1)
        )
        return f"{header}\n{numbered}{truncated_note}"
    return f"{header}\n{excerpt}{truncated_note}"


@dataclass(frozen=True)
class FanoutTarget:
    """One independent read-only target inside an elastic fan-out wave."""

    id: str
    goal: str
    paths: tuple[str, ...] = ()
    reads: tuple[tuple[str, dict[str, Any]], ...] = ()
    synthesize: bool = True


@dataclass(frozen=True)
class FanoutTargetResult:
    """Result returned by one ephemeral E-core."""

    target_id: str
    core_id: str
    goal: str
    status: str
    summary: str = ""
    handles: tuple[str, ...] = ()
    tool_calls: int = 0
    elapsed_ms: float = 0.0
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    synthesized: bool = False
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "target_id": self.target_id,
            "core_id": self.core_id,
            "goal": self.goal[:120],
            "status": self.status,
            "synthesized": self.synthesized,
            "summary": self.summary,
            "handles": list(self.handles),
            "tool_calls": self.tool_calls,
            "elapsed_ms": round(self.elapsed_ms, 2),
        }
        if self.cost_usd > 0:
            out["cost_usd"] = round(self.cost_usd, 6)
        if self.tokens_in or self.tokens_out:
            out["tokens_in"] = self.tokens_in
            out["tokens_out"] = self.tokens_out
        if self.error:
            out["error"] = self.error
        return out


@dataclass(frozen=True)
class FanoutReport:
    """Aggregated result of a ``1 -> N -> 1`` elastic read fan-out wave."""

    status: str
    requested_targets: int
    completed: int
    failed: int
    permitted_concurrency: int
    peak_cores: int
    total_tool_calls: int
    wall_ms: float
    effective_aps: float
    e_core_cost_usd: float
    total_tokens_in: int = 0
    total_tokens_out: int = 0
    synthesized_count: int = 0
    results: tuple[FanoutTargetResult, ...] = field(default_factory=tuple)
    warning: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": "elastic_fanout",
            "status": self.status,
            "requested_targets": self.requested_targets,
            "completed": self.completed,
            "failed": self.failed,
            "synthesized": self.synthesized_count,
            "permitted_concurrency": self.permitted_concurrency,
            "peak_cores": self.peak_cores,
            "total_tool_calls": self.total_tool_calls,
            "wall_ms": round(self.wall_ms, 2),
            "effective_aps": round(self.effective_aps, 3),
            "e_core_cost_usd": round(self.e_core_cost_usd, 6),
            "total_tokens_in": self.total_tokens_in,
            "total_tokens_out": self.total_tokens_out,
            "results": [r.to_dict() for r in self.results],
        }
        if self.warning:
            payload["warning"] = self.warning
        return payload


def _is_rate_limit_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "429" in text or "rate limit" in text or "ratelimit" in text


_DIR_READ_ERROR_MARKERS = (
    "not a file",
    "is a directory",
    "eisdir",
)
_DIRECTORY_PEEK_CANDIDATES = (
    "README.md",
    "package.json",
    "pyproject.toml",
    "Cargo.toml",
    "mix.exs",
    "go.mod",
    "Dockerfile",
)


def _is_workspace_directory(workspace_root: Optional[Path], raw_path: str) -> bool:
    """Safely check if ``raw_path`` resolves to a directory inside ``workspace_root``."""
    if workspace_root is None or not raw_path:
        return False
    try:
        root = workspace_root.resolve()
        candidate = (root / raw_path).resolve()
        candidate.relative_to(root)
        return candidate.is_dir()
    except (OSError, ValueError):
        return False


def _plan_reads_for_paths(
    workspace_root: Optional[Path], paths: Sequence[str]
) -> list[tuple[str, dict[str, Any]]]:
    """Plan read-only calls for ``paths``: directories list + peek manifests/README."""
    planned: list[tuple[str, dict[str, Any]]] = []
    dir_paths: list[str] = []
    for p in paths:
        if _is_workspace_directory(workspace_root, p):
            planned.append(("list_files", {"path": p}))
            dir_paths.append(p)
        else:
            planned.append(("read_file", {"path": p}))

    # Fill any spare read budget (up to _MAX_READS_PER_TARGET) with high-signal
    # manifest/README files inside passed directories so Wave 1 gets real file
    # content alongside directory listings.
    if workspace_root is not None and dir_paths and len(planned) < _MAX_READS_PER_TARGET:
        try:
            root = workspace_root.resolve()
        except OSError:
            root = None
        if root is not None:
            seen_files = {
                str(args.get("path") or "") for tn, args in planned if tn == "read_file"
            }
            for dp in dir_paths:
                if len(planned) >= _MAX_READS_PER_TARGET:
                    break
                added_for_dir = 0
                for fname in _DIRECTORY_PEEK_CANDIDATES:
                    if len(planned) >= _MAX_READS_PER_TARGET or added_for_dir >= 2:
                        break
                    rel = f"{dp.rstrip('/')}/{fname}" if dp not in {".", "./"} else fname
                    if rel in seen_files:
                        continue
                    try:
                        cand = (root / rel).resolve()
                        cand.relative_to(root)
                        if cand.is_file():
                            planned.append(("read_file", {"path": rel}))
                            seen_files.add(rel)
                            added_for_dir += 1
                    except (OSError, ValueError):
                        continue
    return planned[:_MAX_READS_PER_TARGET]


def _looks_like_directory_read_error(text: str) -> bool:
    lowered = (text or "").strip().lower()
    if not lowered or len(lowered) > 400:
        return False
    return any(marker in lowered for marker in _DIR_READ_ERROR_MARKERS)


class ElasticFanoutExecutor:
    """Runs stateless read-only E-core surge waves bounded by ``ElasticBudgetGovernor``."""

    def __init__(
        self,
        *,
        session_id: str,
        elastic_config: Optional[ElasticRuntimeConfig] = None,
        governor: Optional[ElasticBudgetGovernor] = None,
        arbiter: Optional[ResourceArbiter] = None,
        primary_model_config: Any = None,
        llm_fn: Optional[ECoreLLMCallable] = None,
        emit_event: Optional[Callable[[str, dict[str, Any]], Any]] = None,
        workspace_root: Optional[Path] = None,
    ) -> None:
        self.session_id = session_id or "default"
        self.config = elastic_config or resolve_elastic_config()
        self.governor = governor or get_session_governor(
            self.session_id, config=self.config
        )
        self.arbiter = arbiter or ResourceArbiter()
        self.primary_model_config = primary_model_config
        self._llm_fn = llm_fn
        self._emit_event = emit_event
        self.workspace_root = Path(workspace_root) if workspace_root is not None else None

    async def _call_llm_with_backoff(
        self, prompt: str, *, max_retries: int = 2
    ) -> tuple[str, float, int, int]:
        delay = 0.15
        for attempt in range(max_retries + 1):
            try:
                if self._llm_fn is not None:
                    return await self._llm_fn(prompt)
                return await default_ecore_llm_call(
                    prompt,
                    primary_model_config=self.primary_model_config,
                    elastic_config=self.config,
                    timeout_seconds=_FANOUT_LLM_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                if attempt < max_retries and _is_rate_limit_error(exc):
                    await asyncio.sleep(delay)
                    delay *= 2.0
                    continue
                raise
        return "", 0.0, 0, 0

    async def run_wave(
        self,
        targets: Sequence[FanoutTarget],
        execute_read: ReadToolExecutor,
        *,
        requested_concurrency: Optional[int] = None,
    ) -> FanoutReport:
        """Execute ``targets`` concurrently across up to ``permitted_cores`` E-cores."""
        if not targets:
            return FanoutReport(
                status="completed",
                requested_targets=0,
                completed=0,
                failed=0,
                permitted_concurrency=0,
                peak_cores=0,
                total_tool_calls=0,
                wall_ms=0.0,
                effective_aps=0.0,
                e_core_cost_usd=0.0,
            )

        clamped_targets = list(targets[:_MAX_TARGETS_PER_WAVE])
        desired = min(
            len(clamped_targets),
            requested_concurrency
            if requested_concurrency is not None and requested_concurrency > 0
            else len(clamped_targets),
            MAX_SURGE_CORES,
        )
        decision = self.governor.admit(desired, kind="fanout")
        board = get_session_blackboard(self.session_id)
        if decision.warning_note:
            await board.add_steering_note("E0", decision.warning_note, priority="normal")
        if not decision.allowed or decision.permitted_cores <= 0:
            return FanoutReport(
                status="blocked_by_governor",
                requested_targets=len(clamped_targets),
                completed=0,
                failed=len(clamped_targets),
                permitted_concurrency=0,
                peak_cores=0,
                total_tool_calls=0,
                wall_ms=0.0,
                effective_aps=0.0,
                e_core_cost_usd=0.0,
                warning=decision.warning_note or decision.reason,
            )

        granted = self.governor.acquire_slots(decision.permitted_cores)
        if granted <= 0:
            return FanoutReport(
                status="blocked_by_governor",
                requested_targets=len(clamped_targets),
                completed=0,
                failed=len(clamped_targets),
                permitted_concurrency=0,
                peak_cores=0,
                total_tool_calls=0,
                wall_ms=0.0,
                effective_aps=0.0,
                e_core_cost_usd=0.0,
                warning="no_slots_available",
            )

        wave_tracker = ElasticWaveTracker(
            session_id=self.session_id,
            emit_event=self._emit_event,
            label="elastic_fanout",
        )
        await wave_tracker.start_wave(len(clamped_targets))

        sem = asyncio.Semaphore(granted)
        active_now = 0
        peak_cores = 0
        t0 = time.perf_counter()

        async def _run_one(idx: int, target: FanoutTarget) -> FanoutTargetResult:
            nonlocal active_now, peak_cores
            core_label = f"E{idx + 1}"
            async with sem:
                active_now += 1
                peak_cores = max(peak_cores, active_now)
                t_item = time.perf_counter()
                tracker_core_id = await wave_tracker.core_started(
                    idx + 1,
                    f"fanout:{target.id}",
                    {"goal": target.goal[:80]},
                    tier="L2",
                    eager=False,
                    core_id_override=core_label,
                    lock_class_override="read_only",
                )
                try:
                    # Build read plan: explicit reads, else paths -> list_files (+ manifest peek) / read_file
                    planned_reads: list[tuple[str, dict[str, Any]]] = list(target.reads)
                    if not planned_reads and target.paths:
                        planned_reads = _plan_reads_for_paths(
                            self.workspace_root, target.paths
                        )
                    planned_reads = planned_reads[:_MAX_READS_PER_TARGET]

                    # Enforce strict READ-ONLY invariant before touching any tool
                    for tool_name, tool_args in planned_reads:
                        if not _is_allowed_fanout_read(tool_name, tool_args):
                            dur_ms = (time.perf_counter() - t_item) * 1000.0
                            await wave_tracker.core_finished(
                                tracker_core_id,
                                status="aborted",
                                elapsed_ms=dur_ms,
                                detail=f"blocked_non_read_only:{tool_name}",
                            )
                            return FanoutTargetResult(
                                target_id=target.id,
                                core_id=core_label,
                                goal=target.goal,
                                status="blocked_non_read_only",
                                elapsed_ms=dur_ms,
                                error=(
                                    f"Tool '{tool_name}' is not allowed in read-only "
                                    "elastic_fanout (execute_command requires a provably "
                                    "read-only command such as git status/branch/log/diff/worktree list)"
                                ),
                            )

                    async def _do_read(
                        tool_name: str, tool_args: dict[str, Any]
                    ) -> tuple[str, dict[str, Any], str, str]:
                        eff_tool = tool_name
                        eff_args = tool_args
                        async with self.arbiter.acquire(eff_tool, eff_args):
                            out = await execute_read(eff_tool, eff_args)
                        text = (
                            json.dumps(out, default=str)
                            if isinstance(out, (dict, list))
                            else str(out or "")
                        )
                        # Fallback: if read_file rejected a directory path, auto-retry list_files
                        if eff_tool == "read_file" and _looks_like_directory_read_error(
                            text
                        ):
                            dir_path = str(
                                eff_args.get("path") or eff_args.get("file_path") or ""
                            ).strip()
                            if dir_path:
                                eff_tool = "list_files"
                                eff_args = {"path": dir_path}
                                async with self.arbiter.acquire(eff_tool, eff_args):
                                    out2 = await execute_read(eff_tool, eff_args)
                                text = (
                                    json.dumps(out2, default=str)
                                    if isinstance(out2, (dict, list))
                                    else str(out2 or "")
                                )
                        ref_id = f"fanout-{target.id}-{uuid.uuid4().hex[:6]}"
                        handle = get_default_output_handle_store().register(ref_id, text)
                        return eff_tool, eff_args, text, handle.ref_id

                    read_outputs = await asyncio.gather(
                        *(_do_read(tn, ta) for tn, ta in planned_reads)
                    )
                    handles = tuple(h for _, _, _, h in read_outputs)
                    tool_count = len(read_outputs)
                    combined_preview = "\n---\n".join(
                        _format_read_for_synthesis(tn, ta, h, txt)
                        for tn, ta, txt, h in read_outputs
                    )

                    summary = ""
                    cost_usd = 0.0
                    tokens_in = 0
                    tokens_out = 0
                    synthesized = False
                    can_synthesize = bool(
                        target.synthesize
                        and (
                            self._llm_fn is not None
                            or self.primary_model_config is not None
                            or bool(self.config.fast_model)
                        )
                    )
                    if can_synthesize:
                        prompt = _SYNTHESIS_PROMPT.format(
                            goal=target.goal,
                            outputs=combined_preview[:_MAX_SYNTHESIS_INPUT_CHARS]
                            or "(no direct files read)",
                        )
                        (
                            summary_raw,
                            cost_usd,
                            tokens_in,
                            tokens_out,
                        ) = await self._call_llm_with_backoff(prompt)
                        cleaned = summary_raw.strip()
                        if cleaned:
                            summary = cleaned[:_MAX_SUMMARY_CHARS]
                            synthesized = True
                        else:
                            summary = combined_preview[:400]
                    else:
                        summary = combined_preview[:400]

                    # Publish verified handle fact + labeled E-core summary to SharedBlackboard
                    if handles:
                        await board.set_fact(
                            core_label,
                            f"fanout:{target.id}:ref",
                            f"{tool_count} read(s) for '{target.goal[:80]}'",
                            tier="L2",
                            confidence=1.0,
                            verified=True,
                            handle_id=handles[0],
                        )
                    if summary:
                        await board.set_fact(
                            core_label,
                            f"fanout:{target.id}",
                            summary,
                            tier="L2",
                            confidence=0.85,
                            verified=not synthesized,
                            handle_id=handles[0] if handles else None,
                        )

                    dur_ms = (time.perf_counter() - t_item) * 1000.0
                    await wave_tracker.core_finished(
                        tracker_core_id,
                        status="done",
                        elapsed_ms=dur_ms,
                        detail=target.goal[:80],
                    )
                    return FanoutTargetResult(
                        target_id=target.id,
                        core_id=core_label,
                        goal=target.goal,
                        status="completed",
                        summary=summary,
                        handles=handles,
                        tool_calls=tool_count,
                        elapsed_ms=dur_ms,
                        cost_usd=cost_usd,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        synthesized=synthesized,
                    )
                except Exception as exc:
                    dur_ms = (time.perf_counter() - t_item) * 1000.0
                    logger.debug("Fanout target %s failed: %s", target.id, exc)
                    await wave_tracker.core_finished(
                        tracker_core_id,
                        status="aborted",
                        elapsed_ms=dur_ms,
                        detail=f"error:{type(exc).__name__}",
                    )
                    return FanoutTargetResult(
                        target_id=target.id,
                        core_id=core_label,
                        goal=target.goal,
                        status="error",
                        elapsed_ms=dur_ms,
                        error=str(exc),
                    )
                finally:
                    active_now -= 1

        try:
            item_results = await asyncio.gather(
                *(_run_one(i, tgt) for i, tgt in enumerate(clamped_targets))
            )
        finally:
            self.governor.release_slots(granted)
            await wave_tracker.finish_wave()

        wall_ms = max(0.01, (time.perf_counter() - t0) * 1000.0)
        completed = sum(1 for r in item_results if r.status == "completed")
        failed = len(item_results) - completed
        total_tools = sum(r.tool_calls for r in item_results)
        total_cost = sum(r.cost_usd for r in item_results)
        total_tokens_in = sum(r.tokens_in for r in item_results)
        total_tokens_out = sum(r.tokens_out for r in item_results)
        synthesized_count = sum(1 for r in item_results if r.synthesized)
        # Actions include both read tool calls and completed E-core syntheses
        total_actions = total_tools + completed
        effective_aps = total_actions / (wall_ms / 1000.0)
        sum_item_ms = sum(r.elapsed_ms for r in item_results)
        wall_saved_ms = max(0.0, sum_item_ms - wall_ms)

        self.governor.record_e_core_outcome(
            cost_usd=total_cost,
            hit=completed > 0,
            wall_saved_ms=wall_saved_ms,
            aborted=False,
            surge_width=peak_cores,
        )
        self._emit_trace(
            requested=len(clamped_targets),
            completed=completed,
            failed=failed,
            peak_cores=peak_cores,
            wall_ms=wall_ms,
            wall_saved_ms=wall_saved_ms,
            cost_usd=total_cost,
            total_tools=total_tools,
            tokens_in=total_tokens_in,
            tokens_out=total_tokens_out,
            synthesized_count=synthesized_count,
        )

        status = (
            "completed"
            if failed == 0
            else ("partial" if completed > 0 else "error")
        )
        return FanoutReport(
            status=status,
            requested_targets=len(clamped_targets),
            completed=completed,
            failed=failed,
            permitted_concurrency=granted,
            peak_cores=peak_cores,
            total_tool_calls=total_tools,
            wall_ms=wall_ms,
            effective_aps=effective_aps,
            e_core_cost_usd=total_cost,
            total_tokens_in=total_tokens_in,
            total_tokens_out=total_tokens_out,
            synthesized_count=synthesized_count,
            results=tuple(item_results),
            warning=decision.warning_note,
        )

    def _emit_trace(
        self,
        *,
        requested: int,
        completed: int,
        failed: int,
        peak_cores: int,
        wall_ms: float,
        wall_saved_ms: float,
        cost_usd: float,
        total_tools: int,
        tokens_in: int = 0,
        tokens_out: int = 0,
        synthesized_count: int = 0,
    ) -> None:
        from penguin.telemetry.trace_v1 import (
            TraceV1Record,
            emit_trace_v1,
            trace_v1_enabled,
        )

        if not trace_v1_enabled():
            return
        emit_trace_v1(
            TraceV1Record(
                kind="elastic_core",
                session_id=self.session_id,
                tier="L2",
                tool_name="elastic_fanout",
                exec_ms=round(wall_ms, 2),
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                status="completed" if failed == 0 else ("partial" if completed > 0 else "error"),
                outcome=f"{completed}/{requested}",
                metadata={
                    "trigger": "fanout",
                    "hit": completed > 0,
                    "aborted": False,
                    "cost_usd": round(cost_usd, 6),
                    "wall_saved_ms": round(wall_saved_ms, 2),
                    "surge_width": peak_cores,
                    "total_tool_calls": total_tools,
                    "synthesized_count": synthesized_count,
                },
            )
        )


def build_elastic_fanout_spec(tool_manager: Any) -> Any:
    """Build declarative ``ToolSpec`` for stateless ``1 -> N -> 1`` read fan-out bursts."""
    from penguin.tools.spec_registry import ToolSpec

    def _handler(tool_input: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        raw_targets = tool_input.get("targets")
        if not isinstance(raw_targets, list) or not raw_targets:
            return {
                "action": "elastic_fanout",
                "status": "error",
                "error": "targets must be a non-empty list",
            }
        parsed: list[FanoutTarget] = []
        for idx, item in enumerate(raw_targets[:_MAX_TARGETS_PER_WAVE]):
            if not isinstance(item, Mapping):
                continue
            tid = str(item.get("id") or f"t{idx + 1}").strip()
            goal = str(item.get("goal") or "").strip()
            if not goal:
                continue
            raw_paths = item.get("paths") or []
            paths = tuple(str(p).strip() for p in raw_paths if isinstance(p, str) and p.strip())
            raw_reads = item.get("reads") or []
            reads_list: list[tuple[str, dict[str, Any]]] = []
            if isinstance(raw_reads, list):
                for rd in raw_reads:
                    if isinstance(rd, Mapping) and rd.get("tool"):
                        r_args = rd.get("args")
                        reads_list.append(
                            (
                                str(rd["tool"]).strip(),
                                dict(r_args) if isinstance(r_args, Mapping) else {},
                            )
                        )
            synthesize = bool(item.get("synthesize", True))
            parsed.append(
                FanoutTarget(
                    id=tid,
                    goal=goal,
                    paths=paths,
                    reads=tuple(reads_list),
                    synthesize=synthesize,
                )
            )
        if not parsed:
            return {
                "action": "elastic_fanout",
                "status": "error",
                "error": "No valid fan-out targets with non-empty goal found",
            }

        session_id = str(
            context.get("session_id") or context.get("conversation_id") or "default"
        )
        req_conc = tool_input.get("max_concurrency")
        requested_concurrency = int(req_conc) if isinstance(req_conc, int) else None

        async def _exec_read(tool_name: str, tool_args: dict[str, Any]) -> Any:
            from penguin.runtime.action_execution import dispatch_child

            async def invoke(name: str, args: dict[str, Any]) -> Any:
                return await asyncio.to_thread(
                    tool_manager.execute_tool, name, args, context
                )

            return await dispatch_child(
                f"read_{uuid.uuid4().hex}", tool_name, tool_args, invoke
            )

        primary_mc = getattr(getattr(tool_manager, "config", None), "model_config", None)
        if primary_mc is None:
            cfg_mod = sys.modules.get("penguin.config")
            global_cfg = getattr(cfg_mod, "config", None) if cfg_mod is not None else None
            primary_mc = getattr(global_cfg, "model_config", None)
        bound = get_session_elastic_emitter(session_id)
        emit_bridge: Optional[Callable[[str, dict[str, Any]], Any]] = None
        if bound is not None:
            main_loop, main_emit = bound

            async def _bridge_emit(ev_type: str, payload: dict[str, Any]) -> None:
                if main_loop is not None and not main_loop.is_closed():
                    try:
                        cur_loop = asyncio.get_running_loop()
                    except RuntimeError:
                        cur_loop = None
                    if cur_loop is not main_loop:

                        async def _invoke_on_main() -> None:
                            res = main_emit(ev_type, payload)
                            if asyncio.iscoroutine(res):
                                await res

                        asyncio.run_coroutine_threadsafe(_invoke_on_main(), main_loop)
                        return
                res = main_emit(ev_type, payload)
                if asyncio.iscoroutine(res):
                    await res

            emit_bridge = _bridge_emit

        raw_root = (
            context.get("directory")
            or context.get("project_root")
            or context.get("workspace_root")
            or getattr(tool_manager, "workspace_root", None)
        )
        ws_root = Path(str(raw_root)) if raw_root else None

        executor = ElasticFanoutExecutor(
            session_id=session_id,
            primary_model_config=primary_mc,
            emit_event=emit_bridge,
            workspace_root=ws_root,
        )

        async def _run() -> dict[str, Any]:
            report = await executor.run_wave(
                parsed,
                _exec_read,
                requested_concurrency=requested_concurrency,
            )
            return report.to_dict()

        return tool_manager._execute_async_tool(_run())

    return ToolSpec(
        name="elastic_fanout",
        description=(
            "Single-agent parallel read primitive (NOT a subagent): burst across up to "
            "32 ephemeral, stateless read-only L2 E-cores in parallel (1 -> N -> 1) to "
            "read and summarize multiple independent files/subsystems in one turn. "
            "Safe even when subagents are disabled; strictly read-only (read_file, "
            "grep_search, find_file, list_files, read_ref, plus provably read-only "
            "execute_command such as git status/branch -a/worktree list/log/diff --stat; "
            "mutating or arbitrary shell commands are hard-blocked) and publishes verified "
            "handles and summaries to SharedBlackboard."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "targets": {
                    "type": "array",
                    "description": "Independent read/audit targets (up to 32 in ev_max surge mode).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "goal": {
                                "type": "string",
                                "description": "What this E-core should inspect/extract.",
                            },
                            "paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": (
                                    "Relative file or directory paths "
                                    "(directories automatically use list_files)."
                                ),
                            },
                            "reads": {
                                "type": "array",
                                "description": "Explicit read-only tool calls ({tool, args}).",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "tool": {"type": "string"},
                                        "args": {"type": "object"},
                                    },
                                    "required": ["tool"],
                                },
                            },
                            "synthesize": {
                                "type": "boolean",
                                "default": True,
                            },
                        },
                        "required": ["goal"],
                    },
                },
                "max_concurrency": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_SURGE_CORES,
                    "description": "Optional concurrency cap (governed by budget_mode).",
                },
            },
            "required": ["targets"],
        },
        handler=_handler,
        concurrency=ToolConcurrencyClass.READ_ONLY,
        mutates_state=False,
        requires_approval=False,
        parallel_safe=True,
        risk="low",
        profiles=frozenset({"full", "phase_b"}),
    )
