"""Resource arbitration for concurrent single-agent tool execution.

Classifies tools by body-mutation scope so a single Penguin agent can run
multiple concurrent tool calls without corrupting workspace state:

- ``READ_ONLY``: unlimited concurrent readers across a wave.
- ``SCOPED_WRITE``: exclusive lock per normalized target path; writes to
  disjoint files execute in parallel while same-file writes serialize.
- ``EXCLUSIVE_BODY``: exclusive body lock (mutating shell/process/git ops)
  that drains active readers/writers before running.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from enum import Enum
import json
from pathlib import Path
import shlex
import time
from typing import Any, AsyncIterator, Optional, Sequence

from penguin.tools.runtime import (
    ToolCall,
    ToolExecutionPolicy,
    ToolExecutor,
    ToolResult,
    execute_tool_calls_serially,
    select_tool_calls_for_policy,
)

__all__ = [
    "ToolConcurrencyClass",
    "ArbiterMetrics",
    "ResourceArbiter",
    "is_read_only_shell_command",
    "classify_tool_concurrency",
    "execute_tool_calls_concurrent",
]

READ_ONLY_TOOLS = frozenset(
    {
        "read_file",
        "read_ref",
        "tool_search",
        "enhanced_read",
        "list_files",
        "list_files_filtered",
        "find_files",
        "Find_file",
        "grep_search",
        "search_files",
        "code_search",
        "memory_search",
        "get_context_info",
        "get_agent_status",
        "view_file",
        "read_image",
        "git_status",
        "git_diff",
        "git_log",
        "process_status",
        "process_logs",
    }
)

SCOPED_WRITE_TOOLS = frozenset(
    {
        "write_to_file",
        "enhanced_write",
        "patch_file",
        "patch_files",
        "edit_file",
        "apply_diff",
        "replace_lines",
        "insert_lines",
        "delete_lines",
        "multiedit",
        "write_file",
    }
)

_PATH_KEYS = ("path", "file_path", "filepath", "target_path", "filename")
_SHELL_TOOL_NAMES = frozenset({"execute_command", "bash", "run_command"})
_READ_ONLY_SHELL_BINS = frozenset(
    {
        "cd",
        "ls",
        "pwd",
        "cat",
        "head",
        "tail",
        "wc",
        "cut",
        "tr",
        "stat",
        "file",
        "which",
        "type",
        "dirname",
        "basename",
        "realpath",
        "readlink",
        "tree",
        "du",
        "df",
        "echo",
        "printf",
        "printenv",
        "uname",
        "true",
        "false",
    }
)
_READ_ONLY_GIT_SUBCOMMANDS = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "rev-list",
        "merge-base",
        "cat-file",
        "name-rev",
        "for-each-ref",
        "count-objects",
        "grep",
        "blame",
        "shortlog",
        "describe",
    }
)
_READ_ONLY_GIT_BRANCH_FLAGS = frozenset(
    {
        "-a",
        "--all",
        "-r",
        "--remotes",
        "-v",
        "-vv",
        "--verbose",
        "-l",
        "--list",
        "--show-current",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--sort",
        "--format",
        "--color",
        "--no-color",
        "--abbrev",
        "--no-abbrev",
    }
)
_MUTATING_FIND_PREFIXES = (
    "-delete",
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-fls",
    "-fprint",
)
_MUTATING_GIT_FLAGS = (
    "-c",
    "--config-env",
    "--exec-path",
    "--output",
    "-o",
    "--ext-diff",
    "--textconv",
)


_SAFE_NULL_REDIRECT_TOKENS = ("2>&1", "2>/dev/null", "2> /dev/null", ">/dev/null", "> /dev/null")
_SAFE_SED_FLAGS = frozenset({"-n", "--quiet", "--silent", "-E", "-r", "--regexp-extended"})
_SAFE_SED_SCRIPT_CHARS = frozenset("0123456789,$; \t!pqd=n+~{}")


def _match_safe_redirect(command: str, idx: int) -> int:
    """Return length of a provably harmless stdout/stderr discard or dup at ``idx``, else 0."""
    n = len(command)
    # Match only exact unquoted tokens followed by a shell delimiter or end-of-string.
    for token in _SAFE_NULL_REDIRECT_TOKENS:
        if command.startswith(token, idx):
            end = idx + len(token)
            if end == n or command[end] in {" ", "\t", "\n", ";", "|", "&"}:
                return len(token)
    return 0


def _is_safe_read_only_sed(args: list[str]) -> bool:
    """Return True only when ``sed`` invocation is strictly read-only (no -i/-f/w/e/s)."""
    scripts: list[str] = []
    positionals: list[str] = []
    idx = 0
    end_of_flags = False
    while idx < len(args):
        arg = args[idx]
        if not end_of_flags and arg == "--":
            end_of_flags = True
            idx += 1
            continue
        if not end_of_flags and arg.startswith("-"):
            if arg in _SAFE_SED_FLAGS:
                idx += 1
                continue
            if arg == "-e":
                if idx + 1 >= len(args):
                    return False
                scripts.append(args[idx + 1])
                idx += 2
                continue
            if arg.startswith("--expression="):
                scripts.append(arg.split("=", 1)[1])
                idx += 1
                continue
            # Combined short flags like -nE or -nr (strictly subset of {n, E, r})
            if not arg.startswith("--") and len(arg) > 2 and set(arg[1:]).issubset({"n", "E", "r"}):
                idx += 1
                continue
            return False
        positionals.append(arg)
        idx += 1

    if not scripts:
        if not positionals:
            return False
        scripts.append(positionals[0])

    for script in scripts:
        if not script:
            return False
        # Strip /regex/ address literals (respecting \/ escapes), then allow only
        # strictly read-only line-slicing/printing commands.
        stripped: list[str] = []
        in_regex = False
        esc = False
        for ch in script:
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == "/":
                in_regex = not in_regex
                continue
            if not in_regex:
                stripped.append(ch)
        if in_regex or esc:
            return False
        if not all(ch in _SAFE_SED_SCRIPT_CHARS for ch in stripped):
            return False
    return True


def _split_shell_segments(command: str) -> Optional[list[str]]:
    """Split a shell command on `;`, `|`, `&&`, `||` while respecting quotes.

    Allows provably harmless stderr/stdout discards (``2>/dev/null``, ``2>&1``,
    ``>/dev/null``) while rejecting any other redirections, command substitution,
    backgrounding, or subshells.
    """
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single:
            # Disallow command substitution even inside double quotes.
            if ch == "`" or (ch == "$" and i + 1 < n and command[i + 1] == "("):
                return None
        if not in_single and not in_double:
            # Permit standalone harmless stderr/stdout discard or dup redirects.
            if ch == "2" and (i == 0 or command[i - 1] in {" ", "\t", "\n", ";", "|", "&"}):
                redir_len = _match_safe_redirect(command, i)
                if redir_len:
                    i += redir_len
                    continue
            if ch == ">" and (i == 0 or command[i - 1] in {" ", "\t", "\n", ";", "|", "&"}):
                redir_len = _match_safe_redirect(command, i)
                if redir_len:
                    i += redir_len
                    continue
            if ch in {">", "<", "(", ")"}:
                return None
            if ch == "&":
                if i + 1 < n and command[i + 1] == "&":
                    segments.append("".join(buf))
                    buf = []
                    i += 2
                    continue
                return None
            if ch == "|":
                segments.append("".join(buf))
                buf = []
                i += 2 if (i + 1 < n and command[i + 1] == "|") else 1
                continue
            if ch in {";", "\n"}:
                segments.append("".join(buf))
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1

    if in_single or in_double or escaped:
        return None
    segments.append("".join(buf))
    return [seg.strip() for seg in segments if seg.strip()]


def is_read_only_shell_command(command: str) -> bool:
    """L0 deterministic classifier: True only when ``command`` is provably read-only."""
    text = str(command or "").strip()
    if not text:
        return False
    segments = _split_shell_segments(text)
    if not segments:
        return False

    for seg in segments:
        try:
            tokens = shlex.split(seg)
        except ValueError:
            return False
        if not tokens:
            return False
        # Skip leading VAR=val env assignments.
        idx = 0
        while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
            idx += 1
        if idx >= len(tokens):
            return False
        binary = Path(tokens[idx]).name
        args = tokens[idx + 1 :]

        if binary in _READ_ONLY_SHELL_BINS:
            continue
        if binary in {"rg", "grep", "egrep", "fgrep"}:
            if any(arg == "--pre" or arg.startswith("--pre=") for arg in args):
                return False
            continue
        if binary == "sort":
            if any(
                arg in {"-o", "--output", "--compress-program"}
                or arg.startswith(("-o", "--output=", "--compress-program="))
                for arg in args
            ):
                return False
            continue
        if binary == "uniq":
            # `uniq [flags] [input [output]]` writes to `output` when >=2 positionals.
            positionals = [arg for arg in args if not arg.startswith("-") or arg == "-"]
            if len(positionals) > 1:
                return False
            continue
        if binary == "date":
            if any(
                arg in {"-s", "--set"} or arg.startswith(("-s", "--set="))
                for arg in args
            ):
                return False
            continue
        if binary == "git":
            if any(
                arg in _MUTATING_GIT_FLAGS
                or any(arg.startswith(f"{flag}=") for flag in _MUTATING_GIT_FLAGS)
                for arg in args
            ):
                return False
            if args == ["--version"] or args == ["-v"]:
                continue
            # Skip safe git global options like -C <dir>.
            g_idx = 0
            while g_idx < len(args) and args[g_idx].startswith("-"):
                if args[g_idx] in {"-C", "--git-dir", "--work-tree"}:
                    g_idx += 2
                else:
                    g_idx += 1
            if g_idx >= len(args):
                return False
            sub = args[g_idx]
            sub_args = args[g_idx + 1 :]
            if sub in _READ_ONLY_GIT_SUBCOMMANDS:
                continue
            if sub == "worktree" and sub_args and sub_args[0] == "list":
                continue
            if sub == "remote" and (
                not sub_args
                or all(a in {"-v", "--verbose"} for a in sub_args)
                or (sub_args[0] == "show" and "-n" in sub_args)
            ):
                continue
            if sub == "branch" and all(
                a in _READ_ONLY_GIT_BRANCH_FLAGS
                or a.startswith(("--sort=", "--format=", "--color=", "--contains=", "--merged=", "--no-merged="))
                for a in sub_args
            ):
                continue
            return False
        if binary == "find":
            if any(
                any(arg == p or arg.startswith(p) for p in _MUTATING_FIND_PREFIXES)
                for arg in args
            ):
                return False
            continue
        if binary == "sed":
            if _is_safe_read_only_sed(args):
                continue
            return False
        return False

    return True


def _extract_command_text(arguments: Any) -> Optional[str]:
    parsed: Any = arguments
    if isinstance(arguments, str):
        stripped = arguments.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return None
        else:
            return stripped or None
    if isinstance(parsed, dict):
        cmd = parsed.get("command") or parsed.get("cmd")
        if isinstance(cmd, str) and cmd.strip():
            return cmd.strip()
    return None


class ToolConcurrencyClass(str, Enum):
    """Concurrency safety tier for a single tool invocation."""

    READ_ONLY = "read_only"
    SCOPED_WRITE = "scoped_write"
    EXCLUSIVE_BODY = "exclusive_body"


@dataclass
class ArbiterMetrics:
    """Contention and parallelism telemetry for ``ResourceArbiter``."""

    total_dispatched: int = 0
    read_only_calls: int = 0
    scoped_write_calls: int = 0
    exclusive_body_calls: int = 0
    peak_concurrent: int = 0
    contention_wait_ms: float = 0.0
    write_conflicts: int = 0


def _extract_path_scope(arguments: Any) -> Optional[str]:
    """Extract and normalize a target file path from tool arguments."""
    parsed: Any = arguments
    if isinstance(arguments, str):
        stripped = arguments.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = {}
        else:
            parsed = {}
    if not isinstance(parsed, dict):
        return None
    for key in _PATH_KEYS:
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return str(Path(val.strip()).as_posix())
    return None


def classify_tool_concurrency(
    tool_name: str,
    arguments: Any = None,
) -> tuple[ToolConcurrencyClass, Optional[str]]:
    """Classify a tool call into its concurrency tier and optional scope key."""
    normalized = (tool_name or "").strip().lower()
    if normalized in READ_ONLY_TOOLS or tool_name in READ_ONLY_TOOLS:
        return ToolConcurrencyClass.READ_ONLY, _extract_path_scope(arguments)
    if normalized in SCOPED_WRITE_TOOLS or tool_name in SCOPED_WRITE_TOOLS:
        scope = _extract_path_scope(arguments)
        if scope:
            return ToolConcurrencyClass.SCOPED_WRITE, scope
        return ToolConcurrencyClass.EXCLUSIVE_BODY, None
    if normalized in _SHELL_TOOL_NAMES:
        cmd = _extract_command_text(arguments)
        if cmd and is_read_only_shell_command(cmd):
            return ToolConcurrencyClass.READ_ONLY, None
    return ToolConcurrencyClass.EXCLUSIVE_BODY, None


class ResourceArbiter:
    """Async reader-writer + per-path lock arbiter over one agent's body."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._active_readers: int = 0
        self._active_writers: dict[str, int] = {}
        self._exclusive_held: bool = False
        self._exclusive_owner: Optional[asyncio.Task[Any]] = None
        self._exclusive_depth: int = 0
        self._exclusive_waiters: int = 0
        self._active_total: int = 0
        self.metrics = ArbiterMetrics()

    async def _wait_cond(self, deadline: Optional[float]) -> None:
        if deadline is None:
            await self._cond.wait()
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise asyncio.TimeoutError("ResourceArbiter.acquire timed out")
        await asyncio.wait_for(self._cond.wait(), timeout=remaining)

    @asynccontextmanager
    async def acquire(
        self,
        tool_name: str,
        arguments: Any = None,
        *,
        timeout: Optional[float] = None,
    ) -> AsyncIterator[ToolConcurrencyClass]:
        """Acquire the appropriate lock tier for a tool call.

        Supports same-task re-entrancy when the calling task already holds the
        exclusive body lock (preventing self-deadlock when a supervised tool
        runs nested read-only work on the same task) and optional ``timeout``
        in seconds.
        """
        tier, scope = classify_tool_concurrency(tool_name, arguments)
        t0 = time.perf_counter()
        deadline = (
            (time.monotonic() + max(0.0, float(timeout)))
            if timeout is not None
            else None
        )
        current_task = asyncio.current_task()
        reentrant_exclusive = False

        async with self._cond:
            self.metrics.total_dispatched += 1
            owns_exclusive = (
                self._exclusive_held
                and current_task is not None
                and self._exclusive_owner is current_task
            )
            if tier == ToolConcurrencyClass.READ_ONLY:
                self.metrics.read_only_calls += 1
                if not owns_exclusive:
                    while (
                        self._exclusive_held
                        or self._exclusive_waiters > 0
                        or (
                            scope is not None
                            and self._active_writers.get(scope, 0) > 0
                        )
                    ):
                        await self._wait_cond(deadline)
                self._active_readers += 1
            elif tier == ToolConcurrencyClass.SCOPED_WRITE:
                self.metrics.scoped_write_calls += 1
                assert scope is not None
                if not owns_exclusive:
                    if self._active_writers.get(scope, 0) > 0:
                        self.metrics.write_conflicts += 1
                    while (
                        self._exclusive_held
                        or self._exclusive_waiters > 0
                        or self._active_writers.get(scope, 0) > 0
                    ):
                        await self._wait_cond(deadline)
                self._active_writers[scope] = self._active_writers.get(scope, 0) + 1
            else:
                self.metrics.exclusive_body_calls += 1
                if owns_exclusive:
                    reentrant_exclusive = True
                    self._exclusive_depth += 1
                else:
                    self._exclusive_waiters += 1
                    try:
                        while (
                            self._exclusive_held
                            or self._active_readers > 0
                            or any(
                                count > 0 for count in self._active_writers.values()
                            )
                        ):
                            await self._wait_cond(deadline)
                        self._exclusive_held = True
                        self._exclusive_owner = current_task
                        self._exclusive_depth = 1
                    finally:
                        self._exclusive_waiters -= 1

            wait_ms = (time.perf_counter() - t0) * 1000.0
            if wait_ms > 0.1:
                self.metrics.contention_wait_ms += wait_ms
            self._active_total += 1
            if self._active_total > self.metrics.peak_concurrent:
                self.metrics.peak_concurrent = self._active_total

        try:
            yield tier
        finally:
            async with self._cond:
                self._active_total -= 1
                if tier == ToolConcurrencyClass.READ_ONLY:
                    self._active_readers -= 1
                elif tier == ToolConcurrencyClass.SCOPED_WRITE and scope is not None:
                    remaining = self._active_writers.get(scope, 1) - 1
                    if remaining <= 0:
                        self._active_writers.pop(scope, None)
                    else:
                        self._active_writers[scope] = remaining
                else:
                    self._exclusive_depth = max(0, self._exclusive_depth - 1)
                    if not reentrant_exclusive or self._exclusive_depth == 0:
                        if self._exclusive_depth == 0:
                            self._exclusive_held = False
                            self._exclusive_owner = None
                self._cond.notify_all()


async def execute_tool_calls_concurrent(
    tool_calls: Sequence[ToolCall],
    execute_call: ToolExecutor,
    *,
    arbiter: Optional[ResourceArbiter] = None,
    policy: Optional[ToolExecutionPolicy] = None,
    max_concurrency: int = 8,
    stop_on_approval: bool = True,
) -> list[ToolResult]:
    """Execute a tool batch concurrently via ``ResourceArbiter``, preserving order.

    When ``stop_on_approval`` is True, if any call returns
    ``status == "requires_approval"``, subsequent unstarted calls that have not
    yet acquired their arbiter lock are deferred rather than firing overlapping
    approval prompts in the UI.
    """
    if not tool_calls:
        return []
    active_arbiter = arbiter or ResourceArbiter()
    active_policy = policy or ToolExecutionPolicy()
    selected_calls = select_tool_calls_for_policy(list(tool_calls), active_policy)
    if not selected_calls:
        return []
    sem = asyncio.Semaphore(max(1, max_concurrency))
    ordered_results: list[Optional[ToolResult]] = [None] * len(selected_calls)
    approval_triggered = asyncio.Event()
    deferred_call_names: list[str] = []

    async def _run_one(index: int, call: ToolCall) -> None:
        if stop_on_approval and approval_triggered.is_set():
            tier, _ = classify_tool_concurrency(call.name, call.arguments)
            if tier != ToolConcurrencyClass.READ_ONLY:
                deferred_call_names.append(call.name)
                return
        async with sem:
            if stop_on_approval and approval_triggered.is_set():
                tier, _ = classify_tool_concurrency(call.name, call.arguments)
                if tier != ToolConcurrencyClass.READ_ONLY:
                    deferred_call_names.append(call.name)
                    return
            async with active_arbiter.acquire(call.name, call.arguments):
                if stop_on_approval and approval_triggered.is_set():
                    tier, _ = classify_tool_concurrency(call.name, call.arguments)
                    if tier != ToolConcurrencyClass.READ_ONLY:
                        deferred_call_names.append(call.name)
                        return
                single = await execute_tool_calls_serially(
                    [call], execute_call, policy=active_policy
                )
                res = single[0]
                if stop_on_approval and res.status == "requires_approval":
                    approval_triggered.set()
                ordered_results[index] = res

    await asyncio.gather(*(_run_one(i, call) for i, call in enumerate(selected_calls)))
    results = [result for result in ordered_results if result is not None]
    if deferred_call_names:
        for i, res in enumerate(results):
            if res.status == "requires_approval":
                updated_structured = dict(res.structured_output or {})
                updated_structured["wave_deferred_calls"] = list(deferred_call_names)
                results[i] = replace(res, structured_output=updated_structured)
                break
    return results
