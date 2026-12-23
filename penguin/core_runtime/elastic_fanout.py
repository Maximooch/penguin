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
from penguin.tools.arbiter import ResourceArbiter, ToolConcurrencyClass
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

_MAX_READS_PER_TARGET = 4
_MAX_TARGETS_PER_WAVE = MAX_SURGE_CORES

ReadToolExecutor = Callable[[str, dict[str, Any]], Awaitable[Any]]

_SYNTHESIS_PROMPT = """You are an ephemeral read-only L2 E-core in Penguin.
Summarize the verified read results below for the given goal in <= 3 concise bullet lines.
Cite exact file paths, symbols, or line facts present in the tool output. Do not invent facts.

Goal: {goal}
Read Outputs:
{outputs}
"""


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
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "target_id": self.target_id,
            "core_id": self.core_id,
            "goal": self.goal,
            "status": self.status,
            "summary": self.summary,
            "handles": list(self.handles),
            "tool_calls": self.tool_calls,
            "elapsed_ms": round(self.elapsed_ms, 2),
        }
        if self.cost_usd > 0:
            out["cost_usd"] = round(self.cost_usd, 6)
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
    results: tuple[FanoutTargetResult, ...] = field(default_factory=tuple)
    warning: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": "elastic_fanout",
            "status": self.status,
            "requested_targets": self.requested_targets,
            "completed": self.completed,
            "failed": self.failed,
            "permitted_concurrency": self.permitted_concurrency,
            "peak_cores": self.peak_cores,
            "total_tool_calls": self.total_tool_calls,
            "wall_ms": round(self.wall_ms, 2),
            "effective_aps": round(self.effective_aps, 3),
            "e_core_cost_usd": round(self.e_core_cost_usd, 6),
            "results": [r.to_dict() for r in self.results],
        }
        if self.warning:
            payload["warning"] = self.warning
        return payload


def _is_rate_limit_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "429" in text or "rate limit" in text or "ratelimit" in text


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
                    # Build read plan: explicit reads, else paths -> read_file
                    planned_reads: list[tuple[str, dict[str, Any]]] = list(target.reads)
                    if not planned_reads and target.paths:
                        planned_reads = [
                            ("read_file", {"path": p}) for p in target.paths
                        ]
                    planned_reads = planned_reads[:_MAX_READS_PER_TARGET]

                    # Enforce strict READ-ONLY invariant before touching any tool
                    for tool_name, _ in planned_reads:
                        if tool_name not in FANOUT_READ_ONLY_TOOLS:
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
                                error=f"Tool '{tool_name}' is not allowed in read-only elastic_fanout",
                            )

                    async def _do_read(
                        tool_name: str, tool_args: dict[str, Any]
                    ) -> tuple[str, str, str]:
                        async with self.arbiter.acquire(tool_name, tool_args):
                            out = await execute_read(tool_name, tool_args)
                        text = (
                            json.dumps(out, default=str)
                            if isinstance(out, (dict, list))
                            else str(out or "")
                        )
                        ref_id = f"fanout-{target.id}-{uuid.uuid4().hex[:6]}"
                        handle = get_default_output_handle_store().register(ref_id, text)
                        return tool_name, text, handle.ref_id

                    read_outputs = await asyncio.gather(
                        *(_do_read(tn, ta) for tn, ta in planned_reads)
                    )
                    handles = tuple(h for _, _, h in read_outputs)
                    tool_count = len(read_outputs)
                    combined_preview = "\n---\n".join(
                        f"[{tn} ref={h}]\n{txt[:900]}"
                        for tn, txt, h in read_outputs
                    )

                    summary = ""
                    cost_usd = 0.0
                    if target.synthesize and (
                        self._llm_fn is not None or self.primary_model_config is not None
                    ):
                        prompt = _SYNTHESIS_PROMPT.format(
                            goal=target.goal,
                            outputs=combined_preview[:3000] or "(no direct files read)",
                        )
                        summary_raw, cost_usd, _, _ = await self._call_llm_with_backoff(
                            prompt
                        )
                        summary = summary_raw.strip()[:500]
                    else:
                        summary = combined_preview[:300]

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
                            verified=not (
                                target.synthesize
                                and (
                                    self._llm_fn is not None
                                    or self.primary_model_config is not None
                                )
                            ),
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
            return await asyncio.to_thread(
                tool_manager.execute_tool, tool_name, tool_args, context
            )

        primary_mc = getattr(getattr(tool_manager, "config", None), "model_config", None)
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

        executor = ElasticFanoutExecutor(
            session_id=session_id,
            primary_model_config=primary_mc,
            emit_event=emit_bridge,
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
            "grep_search, find_file, list_files, read_ref) and publishes verified "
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
                                "description": "Relative file paths to read.",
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
