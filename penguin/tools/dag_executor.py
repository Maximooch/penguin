"""Promise-pipelined DAG tool executor (Codemode / batched multi-hop calls).

Allows a model to emit a dependency graph of tool calls in a single turn where
downstream steps reference upstream outputs via ``$ref:<step_id>`` or
``$ref:<step_id>.<field>[<idx>]`` expressions. Independent steps in each
topological wave execute concurrently through ``ResourceArbiter``, collapsing
multi-hop read/search/inspect chains into one LLM round-trip.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from penguin.tools.arbiter import ResourceArbiter, ToolConcurrencyClass
from penguin.tools.spec_registry import ToolSpec

__all__ = [
    "DagExecutionReport",
    "DagStep",
    "DagStepResult",
    "build_run_tool_dag_spec",
    "execute_tool_dag",
    "extract_promise_deps",
    "extract_structured_tool_fields",
    "resolve_promise_refs",
]

_REF_PATTERN = re.compile(
    r"\$ref:([A-Za-z_][A-Za-z0-9_-]*)((?:\.[A-Za-z_][A-Za-z0-9_]*|\[\d+\])*)"
)
_PATH_TOKEN = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")
_FIND_SIZE_SUFFIX = re.compile(r"\s+\(\d+\s+bytes\)\s*$")
_MAX_DAG_STEPS = 20


@dataclass(frozen=True)
class DagStep:
    """One node in a promise-pipelined tool DAG."""

    id: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()


@dataclass
class DagStepResult:
    """Outcome of a single DAG step."""

    id: str
    tool: str
    status: str
    output: Any
    elapsed_ms: float
    wave: int
    error: str | None = None
    structured: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "tool": self.tool,
            "status": self.status,
            "output": self.output,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "wave": self.wave,
        }
        if self.structured:
            payload["structured"] = self.structured
        if self.error:
            payload["error"] = self.error
        return payload


@dataclass
class DagExecutionReport:
    """Structured summary returned from ``execute_tool_dag``."""

    status: str
    waves: int
    elapsed_ms: float
    results: dict[str, DagStepResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "steps_run": len(self.results),
            "waves": self.waves,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "results": {sid: res.to_dict() for sid, res in self.results.items()},
        }


def extract_promise_deps(value: Any) -> set[str]:
    """Collect all ``$ref:<step_id>`` dependencies inside ``value``."""
    deps: set[str] = set()
    if isinstance(value, str):
        for match in _REF_PATTERN.finditer(value):
            deps.add(match.group(1))
    elif isinstance(value, Mapping):
        for item in value.values():
            deps.update(extract_promise_deps(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            deps.update(extract_promise_deps(item))
    return deps


def extract_structured_tool_fields(tool_name: str, raw_output: Any) -> dict[str, Any]:
    """Derive lightweight structured fields (``files``, ``matches``, ``lines``) for ``$ref``.

    Preserves 100% compatibility with tools that return formatted strings or
    legacy dicts while making ``$ref:<step>.matches[0]``, ``$ref:<step>.files[0]``,
    and ``$ref:<step>.lines[0]`` work uniformly in ``run_tool_dag``.
    """
    name = str(tool_name or "").strip()
    if isinstance(raw_output, Mapping):
        data = dict(raw_output)
        text = str(data.get("output") or data.get("result") or "")
        data.setdefault("text", text)
        data.setdefault("lines", text.splitlines())
        if name in {"execute_command", "process_poll", "process_start"}:
            data.setdefault("stdout", str(data.get("output") or ""))
        return data

    if name == "grep_search" and isinstance(raw_output, list):
        matches: list[dict[str, str]] = []
        files: list[str] = []
        seen_files: set[str] = set()
        text_parts: list[str] = []
        for item in raw_output:
            if not isinstance(item, Mapping):
                continue
            item_text = str(item.get("text") or "")
            text_parts.append(item_text)
            file_path = ""
            match_text = str(item.get("match") or "")
            if item.get("source") == "files":
                file_path = str(item.get("path") or "")
            elif "source" not in item:
                # Legacy text blocks put the path on the first line. Never
                # accept metadata from arbitrary file or conversation text.
                first = item_text.partition("\n")[0]
                if first.startswith("File: "):
                    file_path = first.removeprefix("File: ").strip()
                if "\nMatch: " in item_text:
                    match_text = item_text.rsplit("\nMatch: ", 1)[1].strip()
            if file_path and file_path not in seen_files:
                seen_files.add(file_path)
                files.append(file_path)
            matches.append({"file": file_path, "match": match_text, "text": item_text})
        joined = "\n".join(text_parts)
        return {
            "files": files,
            "paths": list(files),
            "matches": matches,
            "text": joined,
            "lines": joined.splitlines(),
        }

    text = str(raw_output if raw_output is not None else "")
    lines = text.splitlines()
    if name == "list_files":
        files = []
        dirs = []
        entries = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("Files in:"):
                continue
            entries.append(stripped)
            if stripped.endswith("/"):
                dirs.append(stripped.rstrip("/"))
            else:
                files.append(stripped)
        return {
            "files": files,
            "dirs": dirs,
            "entries": entries,
            "paths": list(files),
            "text": text,
            "lines": lines,
        }

    if name in {"find_file", "find_files"}:
        found: list[str] = []
        for line in lines:
            stripped = line.strip()
            if (
                not stripped
                or stripped.startswith("Found ")
                or stripped.startswith("No files matching")
            ):
                continue
            cleaned = _FIND_SIZE_SUFFIX.sub("", stripped).strip()
            if cleaned:
                found.append(cleaned)
        return {
            "matches": found,
            "files": list(found),
            "paths": list(found),
            "text": text,
            "lines": lines,
        }

    return {"text": text, "lines": lines}


def _resolve_path(root: Any, path_expr: str) -> Any:
    current = root
    for match in _PATH_TOKEN.finditer(path_expr):
        attr, idx_str = match.group(1), match.group(2)
        if attr is not None:
            if attr == "lines" and isinstance(current, str):
                current = current.splitlines()
            elif attr == "text" and isinstance(current, str):
                current = current
            elif isinstance(current, Mapping) and attr in current:
                current = current[attr]
            else:
                raise KeyError(f"Field '{attr}' not found in promise result")
        elif idx_str is not None:
            idx = int(idx_str)
            if isinstance(current, (list, tuple)) and 0 <= idx < len(current):
                current = current[idx]
            else:
                raise IndexError(f"Index [{idx}] out of range in promise result")
    return current


def resolve_promise_refs(value: Any, outputs: Mapping[str, Any]) -> Any:
    """Resolve ``$ref:<step_id>[.path]`` expressions against completed outputs."""
    if isinstance(value, str):
        exact = _REF_PATTERN.fullmatch(value.strip())
        if exact is not None:
            step_id, path_expr = exact.group(1), exact.group(2)
            if step_id not in outputs:
                raise KeyError(f"Unknown promise reference: {step_id}")
            return _resolve_path(outputs[step_id], path_expr)

        def _sub(match: re.Match[str]) -> str:
            step_id, path_expr = match.group(1), match.group(2)
            if step_id not in outputs:
                raise KeyError(f"Unknown promise reference: {step_id}")
            resolved = _resolve_path(outputs[step_id], path_expr)
            return str(resolved)

        return _REF_PATTERN.sub(_sub, value)
    if isinstance(value, Mapping):
        return {k: resolve_promise_refs(v, outputs) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_promise_refs(v, outputs) for v in value]
    return value


def _topological_waves(steps: Sequence[DagStep]) -> list[list[DagStep]]:
    by_id: dict[str, DagStep] = {}
    for step in steps:
        if step.id in by_id:
            raise ValueError(f"Duplicate DAG step id: {step.id}")
        by_id[step.id] = step

    deps_by_id: dict[str, set[str]] = {}
    for step in steps:
        inferred = extract_promise_deps(step.args)
        combined = set(step.depends_on) | inferred
        unknown = combined - set(by_id)
        if unknown:
            raise ValueError(
                f"Step '{step.id}' references unknown step(s): {sorted(unknown)}"
            )
        if step.id in combined:
            raise ValueError(f"Step '{step.id}' cannot depend on itself")
        deps_by_id[step.id] = combined

    remaining = dict(deps_by_id)
    completed: set[str] = set()
    waves: list[list[DagStep]] = []
    while remaining:
        ready_ids = [
            step.id
            for step in steps
            if step.id in remaining and remaining[step.id].issubset(completed)
        ]
        if not ready_ids:
            raise ValueError(
                f"Cycle detected in tool DAG among steps: {sorted(remaining)}"
            )
        waves.append([by_id[sid] for sid in ready_ids])
        for sid in ready_ids:
            remaining.pop(sid)
            completed.add(sid)
    return waves


async def execute_tool_dag(
    steps: Sequence[DagStep],
    execute_one: Callable[[str, dict[str, Any]], Awaitable[Any]],
    *,
    arbiter: ResourceArbiter | None = None,
    max_steps: int = _MAX_DAG_STEPS,
    stop_on_error: bool = True,
) -> DagExecutionReport:
    """Execute a promise-pipelined DAG in topological concurrent waves."""
    if not steps:
        return DagExecutionReport(status="completed", waves=0, elapsed_ms=0.0, results={})
    if len(steps) > max_steps:
        raise ValueError(f"DAG exceeds max_steps ({len(steps)} > {max_steps})")

    t0 = time.perf_counter()
    waves = _topological_waves(steps)
    active_arbiter = arbiter or ResourceArbiter()
    outputs: dict[str, Any] = {}
    results: dict[str, DagStepResult] = {}
    overall_status = "completed"

    for wave_idx, wave_steps in enumerate(waves, start=1):

        async def _run_step(step: DagStep) -> DagStepResult:
            step_t0 = time.perf_counter()
            try:
                resolved_args = resolve_promise_refs(step.args, outputs)
                if not isinstance(resolved_args, dict):
                    resolved_args = {}
                async with active_arbiter.acquire(step.tool, resolved_args):
                    out = await execute_one(step.tool, resolved_args)
                structured = extract_structured_tool_fields(step.tool, out)
                step_error: str | None = None
                step_status = "completed"
                if isinstance(out, Mapping):
                    raw_err = out.get("error")
                    raw_status = str(out.get("status") or "").strip().lower()
                    if raw_status == "error" or raw_err:
                        step_status = "error"
                        step_error = str(raw_err or out.get("result") or "tool error")
                return DagStepResult(
                    id=step.id,
                    tool=step.tool,
                    status=step_status,
                    output=out,
                    elapsed_ms=(time.perf_counter() - step_t0) * 1000.0,
                    wave=wave_idx,
                    error=step_error,
                    structured=structured,
                )
            except Exception as exc:
                return DagStepResult(
                    id=step.id,
                    tool=step.tool,
                    status="error",
                    output="",
                    elapsed_ms=(time.perf_counter() - step_t0) * 1000.0,
                    wave=wave_idx,
                    error=str(exc),
                )

        wave_results = await asyncio.gather(*(_run_step(s) for s in wave_steps))
        wave_failed = False
        for res in wave_results:
            results[res.id] = res
            outputs[res.id] = res.structured if res.structured else res.output
            if res.status != "completed":
                wave_failed = True
        if wave_failed:
            overall_status = "error"
            if stop_on_error:
                break

    return DagExecutionReport(
        status=overall_status,
        waves=len(waves),
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        results=results,
    )


def build_run_tool_dag_spec(tool_manager: Any) -> ToolSpec:
    """Create the declarative ``run_tool_dag`` ``ToolSpec`` bound to ``tool_manager``."""

    def _handler(tool_input: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        raw_steps = tool_input.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            return {"status": "error", "error": "steps must be a non-empty list"}
        parsed_steps: list[DagStep] = []
        for idx, item in enumerate(raw_steps):
            if not isinstance(item, Mapping):
                return {"status": "error", "error": f"step[{idx}] must be an object"}
            step_id = str(item.get("id") or f"step_{idx + 1}").strip()
            tool_name = str(item.get("tool") or "").strip()
            if not tool_name:
                return {"status": "error", "error": f"step '{step_id}' missing tool"}
            if tool_name == "run_tool_dag":
                return {"status": "error", "error": "Nested run_tool_dag is not allowed"}
            args = item.get("args")
            deps = item.get("depends_on") or ()
            parsed_steps.append(
                DagStep(
                    id=step_id,
                    tool=tool_name,
                    args=dict(args) if isinstance(args, Mapping) else {},
                    depends_on=tuple(str(d) for d in deps) if isinstance(deps, (list, tuple)) else (),
                )
            )
        stop_on_error = bool(tool_input.get("stop_on_error", True))

        async def _exec_one(name: str, args: dict[str, Any]) -> Any:
            return await asyncio.to_thread(
                tool_manager.execute_tool, name, args, context
            )

        async def _run() -> dict[str, Any]:
            report = await execute_tool_dag(
                parsed_steps,
                _exec_one,
                stop_on_error=stop_on_error,
            )
            return report.to_dict()

        return tool_manager._execute_async_tool(_run())

    return ToolSpec(
        name="run_tool_dag",
        description=(
            "Execute a multi-step tool DAG in one turn with promise pipelining. "
            "Steps can reference prior step outputs using $ref:<step_id> or "
            "$ref:<step_id>.<field>[0]. Independent steps run in parallel waves."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": "Ordered DAG nodes to execute.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                            "depends_on": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["id", "tool"],
                    },
                },
                "stop_on_error": {
                    "type": "boolean",
                    "default": True,
                },
            },
            "required": ["steps"],
        },
        handler=_handler,
        concurrency=ToolConcurrencyClass.EXCLUSIVE_BODY,
        mutates_state=True,
        requires_approval=False,
        parallel_safe=False,
        risk="medium",
        profiles=frozenset({"full", "core"}),
    )
