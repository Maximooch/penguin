"""Phase B Stall-Triggered Ephemeral E-Core Supervisor (B1a + B1b).

When ``C0`` stalls on a slow shell tool past ``stall_threshold_ms`` (default 3s),
an ephemeral fast-model E-core (``E1``) wakes up under ``ElasticBudgetGovernor``
control to:
- **B1a (Advisory Diagnosis + Read-Only Prefetch):** inspect live command,
  ``expected_long_running`` intent flag, and streaming stdout/stderr; run
  ``READ_ONLY`` file prefetches through ``ResourceArbiter`` and post verified
  ``read_ref`` handles and ``SteeringNote`` guidance onto ``SharedBlackboard``.
- **L1 Runaway Auto-Abort:** when ``expected_long_running=False`` and calibrated
  confidence ``>= min_abort_confidence`` (default ``0.92``), stop runaway
  unintended commands (e.g. unpruned ``node_modules`` scans) immediately.
- **B1b (Speculative Patch Staging):** stage candidate fixes strictly in RAM via
  ``SpeculativePatchBuffer`` (zero disk mutation until ``C0`` commits via
  ``apply_speculative_patch``; automatic rollback if the tool succeeds cleanly).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
import inspect
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal, Optional
import uuid

from penguin.core_runtime.elastic_cores import (
    ElasticWaveTracker,
    StagedPatch,
    get_session_blackboard,
    get_session_patch_buffer,
)
from penguin.core_runtime.elastic_governor import (
    ElasticBudgetGovernor,
    ElasticRuntimeConfig,
    get_session_governor,
    resolve_elastic_config,
)
from penguin.tools.arbiter import ResourceArbiter, ToolConcurrencyClass
from penguin.tools.output_handles import get_default_output_handle_store

__all__ = [
    "ECoreLLMCallable",
    "StallDiagnosis",
    "StallECoreSupervisor",
    "StallSupervisionOutcome",
    "build_apply_speculative_patch_spec",
    "close_ecore_client",
    "default_ecore_llm_call",
    "parse_stall_diagnosis",
    "resolve_fast_ecore_model_config",
]

logger = logging.getLogger(__name__)

# Returns (response_text, cost_usd, tokens_in, tokens_out)
ECoreLLMCallable = Callable[[str], Awaitable[tuple[str, float, int, int]]]

_VALID_ACTIONS = frozenset({"observe", "steer", "abort", "prefetch", "stage_patch"})
_MAX_PREFETCH_PATHS = 4

_STALL_DIAGNOSIS_PROMPT = """You are an ephemeral L1/L2 E-Core supervisor inside Penguin.
A primary core tool call has been running longer than the stall threshold.
Return ONLY a single compact JSON object with these keys:
- "action": one of "observe" | "steer" | "abort" | "prefetch" | "stage_patch"
- "confidence": float 0.0..1.0
- "summary": concise 1-sentence diagnosis (<=160 chars)
- "steering_note": optional concise actionable hint for C0 (<=180 chars) or null
- "prefetch_paths": list of 0..4 safe relative file paths to read-only prefetch
- "patch_path": optional relative file path if live traceback clearly shows a 1-file fix, else null
- "patch_content": optional full file replacement content if patch_path is set, else null

Rules:
- Only choose "abort" if expected_long_running is false AND the command is clearly a runaway/buggy scan or stuck loop (e.g. find over unpruned node_modules, infinite loop) with confidence >= 0.92.
- Watch for hidden full-tree scan traps: commands like `grep -rn ... . | grep -v node_modules` or `find . ... | grep -v node_modules` still traverse all of `node_modules`/`.git` BEFORE piping! When expected_long_running is false and such a command is stalled with no output, choose "abort" (confidence >= 0.92) and steer C0 to pass `--exclude-dir=node_modules` / `-prune` or use `rg` / targeted subdirectories.
- If expected_long_running is true, NEVER choose "abort" — use "observe", "steer", "prefetch", or "stage_patch".
- Prefer read-only "prefetch" or "steer" when uncertain.

Context:
"""


@dataclass(frozen=True)
class StallDiagnosis:
    """Structured decision parsed from an ephemeral stall E-core."""

    action: Literal["observe", "steer", "abort", "prefetch", "stage_patch"] = "observe"
    confidence: float = 0.0
    summary: str = ""
    steering_note: Optional[str] = None
    prefetch_paths: tuple[str, ...] = ()
    patch_path: Optional[str] = None
    patch_content: Optional[str] = None
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass(frozen=True)
class StallSupervisionOutcome:
    """Summary of what the StallECoreSupervisor did for one tool invocation."""

    woke: bool = False
    skipped_reason: str = ""
    cancelled_fast: bool = False
    aborted_process: bool = False
    prefetched_paths: tuple[str, ...] = ()
    staged_patch_id: Optional[str] = None
    rolled_back_patch_id: Optional[str] = None
    diagnosis: Optional[StallDiagnosis] = None
    wall_saved_ms: float = 0.0


_ECORE_MAX_OUTPUT_TOKENS = 2048


def _is_safe_relative_path(raw: str) -> bool:
    if not raw or not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith(("/", "~", "\\")):
        return False
    parts = Path(cleaned).parts
    if not parts or any(p == ".." for p in parts):
        return False
    return True


def parse_stall_diagnosis(
    raw_text: str,
    *,
    cost_usd: float = 0.0,
    latency_ms: float = 0.0,
    tokens_in: int = 0,
    tokens_out: int = 0,
) -> StallDiagnosis:
    """Parse structured JSON ``StallDiagnosis`` defensively from model text."""
    text = str(raw_text or "").strip()
    if not text:
        return StallDiagnosis(
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
    # Strip optional markdown json fences
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    if not candidate.startswith("{"):
        brace = re.search(r"\{.*\}", candidate, re.DOTALL)
        if brace:
            candidate = brace.group(0)
    try:
        data = json.loads(candidate)
    except Exception:
        return StallDiagnosis(
            action="observe",
            confidence=0.0,
            summary=text[:160],
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
    if not isinstance(data, dict):
        return StallDiagnosis(
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )

    raw_action = str(data.get("action") or "observe").strip().lower()
    action: Literal["observe", "steer", "abort", "prefetch", "stage_patch"] = (
        raw_action if raw_action in _VALID_ACTIONS else "observe"
    )  # type: ignore[assignment]
    try:
        conf = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
    except (TypeError, ValueError):
        conf = 0.0

    summary = str(data.get("summary") or "").strip()[:180]
    raw_note = data.get("steering_note")
    steering_note = (
        str(raw_note).strip()[:200]
        if raw_note is not None and str(raw_note).strip()
        else None
    )

    raw_paths = data.get("prefetch_paths") or []
    safe_paths: list[str] = []
    if isinstance(raw_paths, list):
        for p in raw_paths:
            if isinstance(p, str) and _is_safe_relative_path(p):
                safe_paths.append(p.strip())
                if len(safe_paths) >= _MAX_PREFETCH_PATHS:
                    break

    raw_patch_path = data.get("patch_path")
    patch_path = (
        str(raw_patch_path).strip()
        if isinstance(raw_patch_path, str) and _is_safe_relative_path(raw_patch_path)
        else None
    )
    raw_patch_content = data.get("patch_content")
    patch_content = (
        str(raw_patch_content)
        if patch_path and isinstance(raw_patch_content, str) and raw_patch_content
        else None
    )

    return StallDiagnosis(
        action=action,
        confidence=conf,
        summary=summary,
        steering_note=steering_note,
        prefetch_paths=tuple(safe_paths),
        patch_path=patch_path,
        patch_content=patch_content,
        cost_usd=max(0.0, float(cost_usd)),
        latency_ms=max(0.0, float(latency_ms)),
        tokens_in=max(0, int(tokens_in)),
        tokens_out=max(0, int(tokens_out)),
    )


def resolve_fast_ecore_model_config(
    primary_model_config: Any,
    elastic_config: Optional[ElasticRuntimeConfig] = None,
) -> Any:
    """Resolve an isolated fast non-reasoning ``ModelConfig`` for E-core calls."""
    cfg = elastic_config or resolve_elastic_config()
    from penguin.llm.model_config import ModelConfig

    if cfg.fast_model:
        provider = (
            cfg.fast_provider
            or ("openrouter" if "/" in cfg.fast_model else None)
            or getattr(primary_model_config, "provider", None)
            or "openrouter"
        )
        client_pref = (
            "openrouter"
            if provider == "openrouter"
            else (
                getattr(primary_model_config, "client_preference", None) or "native"
            )
        )
        fast_cfg = ModelConfig.for_model(
            model_name=cfg.fast_model,
            provider=provider,
            client_preference=client_pref,
        )
    elif primary_model_config is not None:
        fast_cfg = primary_model_config
    else:
        return None

    try:
        return replace(
            fast_cfg,
            reasoning_enabled=False,
            reasoning_effort=None,
            streaming_enabled=False,
            max_output_tokens=_ECORE_MAX_OUTPUT_TOKENS,
            temperature=0.1,
        )
    except Exception:
        return fast_cfg


async def close_ecore_client(client: Any) -> None:
    """Close ephemeral HTTP/SDK clients before a worker event loop tears down."""
    seen: set[int] = set()
    handler = getattr(client, "client_handler", None)
    targets = [
        client,
        handler,
        getattr(client, "client", None),
        getattr(client, "async_client", None),
        getattr(handler, "client", None),
        getattr(handler, "async_client", None),
        getattr(handler, "_http_client", None),
    ]
    for obj in targets:
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        closer = getattr(obj, "aclose", None) or getattr(obj, "close", None)
        if not callable(closer):
            continue
        try:
            res = closer()
            if inspect.isawaitable(res):
                await res
        except Exception:
            logger.debug("Ignoring error closing ephemeral E-core client", exc_info=True)


def _extract_ecore_usage(client: Any) -> dict[str, Any]:
    """Extract normalized token/cost usage from ``APIClient`` or its provider handler."""
    candidates: list[Any] = []
    for obj in (client, getattr(client, "client_handler", None)):
        if obj is None:
            continue
        getter = getattr(obj, "get_last_usage", None)
        if callable(getter):
            try:
                candidates.append(getter())
            except Exception:
                pass
        raw_attr = getattr(obj, "_last_usage", None)
        if isinstance(raw_attr, dict):
            candidates.append(raw_attr)
    for item in candidates:
        if isinstance(item, dict) and any(
            item.get(k)
            for k in ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens", "cost", "total_cost")
        ):
            return item
    return {}


async def default_ecore_llm_call(
    prompt: str,
    *,
    primary_model_config: Any,
    elastic_config: Optional[ElasticRuntimeConfig] = None,
    timeout_seconds: float = 10.0,
) -> tuple[str, float, int, int]:
    """Execute one isolated, bounded E-core LLM completion via ``APIClient``."""
    fast_cfg = resolve_fast_ecore_model_config(primary_model_config, elastic_config)
    if fast_cfg is None:
        return "", 0.0, 0, 0
    from penguin.llm.api_client import APIClient

    client = APIClient(fast_cfg)
    extra_kwargs: dict[str, Any] = {}
    if (
        getattr(fast_cfg, "provider", None) == "openrouter"
        or getattr(fast_cfg, "client_preference", None) == "openrouter"
    ):
        # Explicitly disable default reasoning on OpenRouter thinking models
        # (e.g. DeepSeek Flash) so fast E-cores do not burn output tokens thinking.
        extra_kwargs["extra_body"] = {"reasoning": {"enabled": False}}

    try:
        response = await asyncio.wait_for(
            client.get_response(
                messages=[{"role": "user", "content": prompt}],
                stream=False,
                max_output_tokens=_ECORE_MAX_OUTPUT_TOKENS,
                **extra_kwargs,
            ),
            timeout=timeout_seconds,
        )
        usage = _extract_ecore_usage(client)
        tokens_in = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        cost_usd = float(usage.get("cost") or usage.get("total_cost") or 0.0)
        return str(response or ""), cost_usd, tokens_in, tokens_out
    finally:
        await close_ecore_client(client)


class StallECoreSupervisor:
    """Supervises slow/stalling shell tools with an ephemeral L1/L2 E-core."""

    def __init__(
        self,
        *,
        session_id: str,
        elastic_config: Optional[ElasticRuntimeConfig] = None,
        governor: Optional[ElasticBudgetGovernor] = None,
        arbiter: Optional[ResourceArbiter] = None,
        primary_model_config: Any = None,
        llm_fn: Optional[ECoreLLMCallable] = None,
    ) -> None:
        self.session_id = session_id or "default"
        self.config = elastic_config or resolve_elastic_config()
        self.governor = governor or get_session_governor(
            self.session_id, config=self.config
        )
        self.arbiter = arbiter or ResourceArbiter()
        self.primary_model_config = primary_model_config
        self._llm_fn = llm_fn

    def _build_prompt(
        self,
        *,
        tool_name: str,
        tool_args: dict[str, Any],
        expected_long_running: bool,
        proc_info: Optional[dict[str, Any]],
        blackboard_snapshot: list[dict[str, Any]],
    ) -> str:
        payload = {
            "tool_name": tool_name,
            "command": (proc_info or {}).get("command") or tool_args.get("command") or "",
            "process_id": (proc_info or {}).get("process_id")
            or tool_args.get("process_id")
            or "",
            "expected_long_running": expected_long_running,
            "elapsed_seconds": (proc_info or {}).get("elapsed_seconds"),
            "recent_output": str((proc_info or {}).get("recent_output") or "")[-1200:],
            "recent_blackboard": blackboard_snapshot[:5],
        }
        return _STALL_DIAGNOSIS_PROMPT + json.dumps(payload, default=str)

    async def _invoke_llm(self, prompt: str) -> tuple[str, float, int, int]:
        if self._llm_fn is not None:
            return await self._llm_fn(prompt)
        return await default_ecore_llm_call(
            prompt,
            primary_model_config=self.primary_model_config,
            elastic_config=self.config,
        )

    async def supervise_tool_execution(
        self,
        tool_coro: Awaitable[Any],
        *,
        tool_name: str,
        tool_args: dict[str, Any],
        call_id: str,
        process_id: Optional[str] = None,
        process_runtime: Any = None,
        cancel_event: Optional[threading.Event] = None,
        read_file_fn: Optional[Callable[[str], Awaitable[str]]] = None,
        wave_tracker: Optional[ElasticWaveTracker] = None,
    ) -> tuple[Any, StallSupervisionOutcome]:
        """Run ``tool_coro`` and wake an ephemeral E-core if it stalls past threshold."""
        tool_task: asyncio.Task[Any] = asyncio.ensure_future(tool_coro)
        threshold_s = max(0.02, self.config.stall_threshold_ms / 1000.0)

        done, _ = await asyncio.wait({tool_task}, timeout=threshold_s)
        if tool_task in done:
            return await tool_task, StallSupervisionOutcome(woke=False)

        board = get_session_blackboard(self.session_id)
        patch_buffer = get_session_patch_buffer(self.session_id)

        decision = self.governor.admit(1, kind="stall")
        if decision.warning_note:
            await board.add_steering_note(
                "E1", decision.warning_note, priority="normal"
            )
        if not decision.allowed:
            result = await tool_task
            return result, StallSupervisionOutcome(
                woke=False, skipped_reason=decision.reason
            )

        granted = self.governor.acquire_slots(1)
        if granted <= 0:
            result = await tool_task
            return result, StallSupervisionOutcome(
                woke=False, skipped_reason="no_slots_available"
            )

        ecore_id = "E1"
        t_ecore_start = time.perf_counter()
        if wave_tracker is not None:
            await wave_tracker.core_started(
                90,
                "stall_diagnose",
                {"tool": tool_name, "process_id": process_id or ""},
                tier="L1",
                eager=False,
                core_id_override=ecore_id,
                lock_class_override="read_only",
            )

        proc_info: Optional[dict[str, Any]] = None
        if process_runtime is not None and process_id:
            getter = getattr(process_runtime, "get_process_info", None)
            if callable(getter):
                proc_info = getter(process_id)

        expected_long_running = bool(
            tool_args.get("expected_long_running", False)
            or (proc_info or {}).get("expected_long_running", False)
        )
        base_revision = board.revision
        bb_snap = await board.snapshot(limit=5)
        prompt = self._build_prompt(
            tool_name=tool_name,
            tool_args=tool_args,
            expected_long_running=expected_long_running,
            proc_info=proc_info,
            blackboard_snapshot=bb_snap,
        )

        ecore_task = asyncio.create_task(self._invoke_llm(prompt))
        try:
            finished, _ = await asyncio.wait(
                {tool_task, ecore_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            # Fast completion race: tool finished before E-core returned -> cancel E-core
            if tool_task in finished and not ecore_task.done():
                ecore_task.cancel()
                try:
                    await asyncio.wait_for(ecore_task, timeout=1.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
                result = await tool_task
                if wave_tracker is not None:
                    await wave_tracker.core_finished(
                        ecore_id,
                        status="done",
                        elapsed_ms=(time.perf_counter() - t_ecore_start) * 1000.0,
                        detail="cancelled_fast_tool_done",
                    )
                return result, StallSupervisionOutcome(woke=True, cancelled_fast=True)

            # E-core returned first (or both completed together)
            raw_text = ""
            cost_usd = 0.0
            tokens_in = 0
            tokens_out = 0
            try:
                raw_text, cost_usd, tokens_in, tokens_out = await ecore_task
            except Exception as exc:
                logger.debug("Stall E-core LLM invocation failed: %s", exc)
                self.governor.record_e_core_outcome(cost_usd=0.0, hit=False)
                result = await tool_task
                if wave_tracker is not None:
                    await wave_tracker.core_finished(
                        ecore_id,
                        status="aborted",
                        elapsed_ms=(time.perf_counter() - t_ecore_start) * 1000.0,
                        detail=f"ecore_error:{type(exc).__name__}",
                    )
                return result, StallSupervisionOutcome(woke=True)

            ecore_latency_ms = (time.perf_counter() - t_ecore_start) * 1000.0
            diagnosis = parse_stall_diagnosis(
                raw_text,
                cost_usd=cost_usd,
                latency_ms=ecore_latency_ms,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )

            aborted_process = False
            prefetched_paths: list[str] = []
            staged_patch_id: Optional[str] = None
            rolled_back_patch_id: Optional[str] = None
            hit = False

            # Re-check live process_info for expected_long_running right before abort gate
            if process_runtime is not None and process_id:
                getter = getattr(process_runtime, "get_process_info", None)
                if callable(getter):
                    live_info = getter(process_id) or {}
                    if live_info.get("expected_long_running"):
                        expected_long_running = True

            # 1. L1 Runaway Auto-Abort Gate (respects expected_long_running=True!)
            if diagnosis.action == "abort" and not tool_task.done():
                if (
                    not expected_long_running
                    and diagnosis.confidence >= self.config.min_abort_confidence
                ):
                    aborted_process = True
                    hit = True
                    if cancel_event is not None:
                        cancel_event.set()
                    if process_runtime is not None and process_id:
                        stopper = getattr(process_runtime, "stop", None)
                        if callable(stopper):
                            try:
                                stopper(process_id)
                            except Exception:
                                logger.debug(
                                    "L1 abort stop failed for %s", process_id, exc_info=True
                                )
                    reason_text = diagnosis.summary or "L1 runaway stall detected"
                    await board.set_fact(
                        ecore_id,
                        f"watchdog:l1_abort:{call_id}",
                        reason_text,
                        tier="L1",
                        confidence=diagnosis.confidence,
                        verified=True,
                    )
                    await board.add_steering_note(
                        ecore_id,
                        diagnosis.steering_note
                        or f"L1 aborted runaway command ({diagnosis.confidence:.2f}): {reason_text}",
                        priority="high",
                    )
                elif expected_long_running:
                    await board.add_steering_note(
                        ecore_id,
                        diagnosis.steering_note
                        or (
                            f"Advisory (expected_long_running=true, not aborted): "
                            f"{diagnosis.summary}"
                        ),
                        priority="normal",
                    )

            # 2. Advisory Steering Note (non-abort actions)
            if diagnosis.steering_note and not aborted_process and diagnosis.action != "abort":
                await board.add_steering_note(
                    ecore_id, diagnosis.steering_note, priority="normal"
                )
                hit = True

            # 3. B1a Read-Only Prefetch under bounded timeout (never block a completed tool!)
            if (
                diagnosis.prefetch_paths
                and read_file_fn is not None
                and not tool_task.done()
            ):
                for rel_path in diagnosis.prefetch_paths[:_MAX_PREFETCH_PATHS]:
                    if tool_task.done():
                        break
                    try:
                        # Reentrant reads must execute on the task holding the
                        # exclusive shell lock. wait_for would create a child
                        # that waits for its own parent to release the lock.
                        async with asyncio.timeout(2.0):
                            async with self.arbiter.acquire(
                                "read_file", {"path": rel_path}, timeout=1.0
                            ):
                                content = str(await read_file_fn(rel_path) or "")
                        if content:
                            handle = get_default_output_handle_store().register(
                                f"prefetch-{call_id}-{len(prefetched_paths)}",
                                content,
                            )
                            await board.set_fact(
                                ecore_id,
                                f"prefetch:{rel_path}",
                                content[:200],
                                tier="L2",
                                confidence=1.0,
                                verified=True,
                                handle_id=handle.ref_id,
                            )
                            prefetched_paths.append(rel_path)
                            hit = True
                    except Exception:
                        logger.debug("E-core prefetch skipped for %s", rel_path, exc_info=True)

            # 4. B1b Speculative Patch Staging (RAM-only, zero disk mutation)
            if (
                self.config.allow_speculative_patch
                and diagnosis.patch_path
                and diagnosis.patch_content
            ):
                patch_id = f"sp_{uuid.uuid4().hex[:8]}"
                staged = StagedPatch(
                    patch_id=patch_id,
                    path=diagnosis.patch_path,
                    content=diagnosis.patch_content,
                    precondition_revision=base_revision,
                    author_core=ecore_id,
                    tokens_spent=tokens_in + tokens_out,
                    metadata={"call_id": call_id, "summary": diagnosis.summary},
                )
                if patch_buffer.stage(staged, reject_on_conflict=True):
                    staged_patch_id = patch_id
                    hit = True

            if diagnosis.summary and not aborted_process:
                await board.set_fact(
                    ecore_id,
                    f"diagnosis:{call_id}",
                    diagnosis.summary,
                    tier="L1",
                    confidence=diagnosis.confidence,
                    verified=False,
                )

            # Wait for the supervised tool to finish
            t_post_ecore = time.perf_counter()
            result = await tool_task
            post_wait_ms = (time.perf_counter() - t_post_ecore) * 1000.0

            if aborted_process and isinstance(result, dict):
                result["status"] = "aborted_by_watchdog"
                result["watchdog_aborted"] = True
                result["watchdog_tier"] = "L1"
                result["watchdog_reason"] = (
                    diagnosis.summary or "L1 runaway stall detected"
                )
                note_line = (
                    f"[L1 E-Core Watchdog aborted runaway process "
                    f"(conf={diagnosis.confidence:.2f}): {result['watchdog_reason']}]"
                )
                existing_res = str(result.get("result") or "")
                if note_line not in existing_res:
                    result["result"] = f"{existing_res}\n{note_line}".strip()

            # Auto-rollback speculative patch if the tool exited cleanly (returncode == 0)
            if staged_patch_id is not None and _tool_result_succeeded(result) and not aborted_process:
                if patch_buffer.rollback(staged_patch_id, reason="tool_succeeded") is not None:
                    rolled_back_patch_id = staged_patch_id
                    staged_patch_id = None
                    hit = False

            # Estimate wall saved: L1 abort saves remaining poll window; prefetch/patch saves overlap
            wall_saved_ms = 0.0
            if aborted_process:
                wall_saved_ms = max(self.config.stall_threshold_ms, 5000.0)
            elif hit:
                wall_saved_ms = max(0.0, ecore_latency_ms + min(post_wait_ms, 2000.0))

            self.governor.record_e_core_outcome(
                cost_usd=diagnosis.cost_usd,
                hit=hit,
                wall_saved_ms=wall_saved_ms,
                aborted=aborted_process,
            )
            self._emit_trace(
                call_id=call_id,
                diagnosis=diagnosis,
                hit=hit,
                aborted=aborted_process,
                wall_saved_ms=wall_saved_ms,
                prefetched_count=len(prefetched_paths),
                staged_patch_id=staged_patch_id,
            )
            if wave_tracker is not None:
                await wave_tracker.core_finished(
                    ecore_id,
                    status="aborted" if aborted_process else "done",
                    elapsed_ms=(time.perf_counter() - t_ecore_start) * 1000.0,
                    detail=diagnosis.summary[:80] or diagnosis.action,
                )

            return result, StallSupervisionOutcome(
                woke=True,
                aborted_process=aborted_process,
                prefetched_paths=tuple(prefetched_paths),
                staged_patch_id=staged_patch_id,
                rolled_back_patch_id=rolled_back_patch_id,
                diagnosis=diagnosis,
                wall_saved_ms=wall_saved_ms,
            )
        finally:
            self.governor.release_slots(granted)

    def _emit_trace(
        self,
        *,
        call_id: str,
        diagnosis: StallDiagnosis,
        hit: bool,
        aborted: bool,
        wall_saved_ms: float,
        prefetched_count: int,
        staged_patch_id: Optional[str],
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
                tier="L1",
                tool_name=f"stall:{diagnosis.action}",
                call_id=call_id,
                exec_ms=round(diagnosis.latency_ms, 2),
                input_tokens=diagnosis.tokens_in,
                output_tokens=diagnosis.tokens_out,
                confidence=round(diagnosis.confidence, 3),
                status="aborted_l1" if aborted else ("hit" if hit else "miss"),
                outcome=diagnosis.action,
                metadata={
                    "trigger": "stall",
                    "hit": hit,
                    "aborted": aborted,
                    "cost_usd": round(diagnosis.cost_usd, 6),
                    "wall_saved_ms": round(wall_saved_ms, 2),
                    "prefetched_count": prefetched_count,
                    "staged_patch_id": staged_patch_id,
                },
            )
        )


def _tool_result_succeeded(result: Any) -> bool:
    if isinstance(result, dict):
        if result.get("watchdog_aborted"):
            return False
        if result.get("error"):
            return False
        rc = result.get("returncode")
        if rc is not None:
            return rc == 0
        return str(result.get("status") or "").lower() in {"ok", "completed"}
    return True


def build_apply_speculative_patch_spec(tool_manager: Any) -> Any:
    """Build declarative ``ToolSpec`` letting ``C0`` list, commit, or discard staged patches."""
    from penguin.tools.spec_registry import ToolSpec

    def _handler(tool_input: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        session_id = str(
            context.get("session_id") or context.get("conversation_id") or "default"
        )
        action = str(tool_input.get("action") or "list").strip().lower()
        patch_id = str(tool_input.get("patch_id") or "").strip()
        buf = get_session_patch_buffer(session_id)

        if action == "list":
            staged = [
                {
                    "patch_id": p.patch_id,
                    "path": p.path,
                    "precondition_revision": p.precondition_revision,
                    "author_core": p.author_core,
                    "content_chars": len(p.content),
                    "summary": str(p.metadata.get("summary") or ""),
                }
                for p in buf.list_staged()
            ]
            return {
                "action": "apply_speculative_patch",
                "status": "ok",
                "staged_patches": staged,
                "count": len(staged),
            }

        if not patch_id:
            return {
                "action": "apply_speculative_patch",
                "status": "error",
                "error": "patch_id is required for commit or discard",
            }

        if action == "discard":
            rolled = buf.rollback(patch_id, reason="discarded_by_C0")
            if rolled is None:
                return {
                    "action": "apply_speculative_patch",
                    "status": "error",
                    "error": f"Unknown or already resolved patch_id: {patch_id}",
                }
            return {
                "action": "apply_speculative_patch",
                "status": "ok",
                "discarded": True,
                "patch_id": patch_id,
                "path": rolled.path,
            }

        if action == "commit":
            patch = buf.get(patch_id)
            if patch is None:
                return {
                    "action": "apply_speculative_patch",
                    "status": "error",
                    "error": f"Unknown or invalidated patch_id: {patch_id}",
                }
            if not _is_safe_relative_path(patch.path):
                buf.rollback(patch_id, reason="unsafe_path")
                return {
                    "action": "apply_speculative_patch",
                    "status": "error",
                    "error": f"Refused unsafe speculative patch path: {patch.path}",
                }

            root = Path(
                str(
                    context.get("directory")
                    or context.get("project_root")
                    or getattr(tool_manager, "workspace_root", None)
                    or "."
                )
            ).resolve()
            target = (root / patch.path).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                buf.rollback(patch_id, reason="outside_workspace")
                return {
                    "action": "apply_speculative_patch",
                    "status": "error",
                    "error": f"Patch target escapes workspace root: {patch.path}",
                }

            def _apply_to_disk(committed_patch: StagedPatch) -> None:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(committed_patch.content, encoding="utf-8")

            committed = buf.commit(patch_id, apply_fn=_apply_to_disk)
            if committed is None:
                return {
                    "action": "apply_speculative_patch",
                    "status": "error",
                    "error": f"Failed to commit patch_id: {patch_id}",
                }
            return {
                "action": "apply_speculative_patch",
                "status": "ok",
                "committed": True,
                "patch_id": committed.patch_id,
                "path": committed.path,
                "bytes_written": len(committed.content.encode("utf-8")),
            }

        return {
            "action": "apply_speculative_patch",
            "status": "error",
            "error": f"Unsupported action '{action}'; expected list, commit, or discard",
        }

    return ToolSpec(
        name="apply_speculative_patch",
        description=(
            "List, commit, or discard RAM-staged speculative patches proposed by "
            "Phase B E-cores. No speculative patch ever mutates disk until explicitly "
            "committed here."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "commit", "discard"],
                    "default": "list",
                    "description": "Operation to perform on staged speculative patches.",
                },
                "patch_id": {
                    "type": "string",
                    "description": "Target staged patch_id (required for commit/discard).",
                },
            },
            "required": ["action"],
        },
        handler=_handler,
        concurrency=ToolConcurrencyClass.SCOPED_WRITE,
        mutates_state=True,
        requires_approval=True,
        risk="medium",
        profiles=frozenset({"full", "phase_b"}),
    )
