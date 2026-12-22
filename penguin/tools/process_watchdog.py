"""Live L0+L1 Watchdog over Penguin's ``ProcessRuntime``.

Monitors real OS subprocess stdout/stderr chunks as they arrive and aborts
doomed commands early using a tiered decision stack:

- **L0 (Spinal Reflex, µs, free):** Deterministic fatal-pattern rules
  (``ModuleNotFoundError``, ``ImportError``, ``SyntaxError``,
  ``IndentationError``, ``Segmentation fault``, ``command not found``).
- **L1 (DecisionProvider, optional, ~40ms):** Jev/Clef-compatible typed
  decision hook invoked only when L0 is inconclusive or output stalls past
  ``stall_threshold_ms``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
import time
from typing import Any, Awaitable, Callable, Literal, Optional, Sequence

from penguin.tools.process_runtime import ProcessRuntime

__all__ = [
    "DecisionTier",
    "DecisionResult",
    "DecisionProvider",
    "L0FatalReflex",
    "WatchedProcessOutcome",
    "run_watched_process",
]

DecisionTier = Literal["L0", "L1", "L2"]

_DEFAULT_FATAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ModuleNotFoundError", re.compile(r"\bModuleNotFoundError\s*:")),
    ("ImportError", re.compile(r"\bImportError\s*:")),
    ("SyntaxError", re.compile(r"\bSyntaxError\s*:")),
    ("IndentationError", re.compile(r"\bIndentationError\s*:")),
    ("SegmentationFault", re.compile(r"Segmentation fault", re.IGNORECASE)),
    ("CommandNotFound", re.compile(r": command not found\b")),
)


@dataclass(frozen=True)
class DecisionResult:
    """Typed decision matching the Jev/Clef decision-model contract."""

    choice: Literal["continue", "abort", "escalate"]
    confidence: float
    tier: DecisionTier
    reason: str = ""
    latency_ms: float = 0.0


DecisionProvider = Callable[[str, Sequence[str], float], Awaitable[DecisionResult]]


class L0FatalReflex:
    """Zero-token deterministic spinal reflex for fatal subprocess errors."""

    def __init__(
        self,
        patterns: Sequence[tuple[str, re.Pattern[str]]] = _DEFAULT_FATAL_PATTERNS,
    ) -> None:
        self._patterns = tuple(patterns)

    def evaluate(self, text: str) -> DecisionResult:
        """Inspect a newly arrived output chunk in microseconds."""
        t0 = time.perf_counter()
        for label, regex in self._patterns:
            match = regex.search(text)
            if match is not None:
                return DecisionResult(
                    choice="abort",
                    confidence=0.99,
                    tier="L0",
                    reason=f"L0 reflex matched {label}",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
        return DecisionResult(
            choice="continue",
            confidence=0.90,
            tier="L0",
            reason="",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )


@dataclass(frozen=True)
class WatchedProcessOutcome:
    """Result and telemetry from running a watched real subprocess."""

    process_id: str
    status: str
    exit_code: Optional[int]
    output: str
    wall_clock_ms: float
    aborted_by_watchdog: bool = False
    decision: Optional[DecisionResult] = None
    l0_checks: int = 0
    l1_calls: int = 0
    chunks_seen: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


async def run_watched_process(
    runtime: ProcessRuntime,
    command: str,
    *,
    cwd: Optional[str] = None,
    timeout_seconds: float = 30.0,
    poll_interval_ms: int = 25,
    stall_threshold_ms: float = 250.0,
    abort_confidence_threshold: float = 0.90,
    l0_reflex: Optional[L0FatalReflex] = None,
    l1_provider: Optional[DecisionProvider] = None,
    enable_watchdog: bool = True,
) -> WatchedProcessOutcome:
    """Start a real subprocess on ``ProcessRuntime`` and monitor it live."""
    t0 = time.perf_counter()
    reflex = l0_reflex or L0FatalReflex()
    started = await asyncio.to_thread(
        runtime.start,
        command,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
    )
    if started.get("error"):
        return WatchedProcessOutcome(
            process_id=str(started.get("process_id") or ""),
            status="error",
            exit_code=None,
            output=str(started["error"]),
            wall_clock_ms=(time.perf_counter() - t0) * 1000.0,
        )

    process_id = str(started["process_id"])
    cursor = 0
    collected_chunks: list[str] = []
    l0_checks = 0
    l1_calls = 0
    last_l1_check_ms = 0.0
    abort_decision: Optional[DecisionResult] = None

    while True:
        polled = await asyncio.to_thread(
            runtime.poll,
            process_id,
            since_sequence=cursor,
            wait_ms=poll_interval_ms,
        )
        next_cursor = polled.get("next_sequence")
        if isinstance(next_cursor, int):
            cursor = next_cursor

        chunk_text = str(polled.get("output") or "")
        if chunk_text:
            collected_chunks.append(chunk_text)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        status = str(polled.get("process_status") or "exited")

        if enable_watchdog and status == "running":
            if chunk_text:
                l0_checks += 1
                verdict = reflex.evaluate(chunk_text)
                if (
                    verdict.choice == "abort"
                    and verdict.confidence >= abort_confidence_threshold
                ):
                    abort_decision = verdict
                    await asyncio.to_thread(
                        runtime.stop, process_id, mode="terminate", timeout=1.0
                    )
                    break

            if (
                l1_provider is not None
                and elapsed_ms >= stall_threshold_ms
                and (elapsed_ms - last_l1_check_ms) >= stall_threshold_ms
            ):
                last_l1_check_ms = elapsed_ms
                l1_calls += 1
                verdict = await l1_provider(command, list(collected_chunks), elapsed_ms)
                if (
                    verdict.choice == "abort"
                    and verdict.confidence >= abort_confidence_threshold
                ):
                    abort_decision = verdict
                    await asyncio.to_thread(
                        runtime.stop, process_id, mode="terminate", timeout=1.0
                    )
                    break

        if status == "exited":
            break

    final_poll = await asyncio.to_thread(
        runtime.poll, process_id, since_sequence=cursor, wait_ms=0
    )
    trailing = str(final_poll.get("output") or "")
    if trailing:
        collected_chunks.append(trailing)

    wall_ms = (time.perf_counter() - t0) * 1000.0
    exit_code = final_poll.get("returncode")
    if exit_code is None:
        exit_code = final_poll.get("exit_code")
    return WatchedProcessOutcome(
        process_id=process_id,
        status=(
            "aborted_by_watchdog"
            if abort_decision
            else str(final_poll.get("process_status") or "exited")
        ),
        exit_code=exit_code,
        output="".join(collected_chunks),
        wall_clock_ms=wall_ms,
        aborted_by_watchdog=abort_decision is not None,
        decision=abort_decision,
        l0_checks=l0_checks,
        l1_calls=l1_calls,
        chunks_seen=len(collected_chunks),
    )
