"""Persistent shell processes with continuous capture and bounded, replayable reads."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import selectors
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from codecs import getincrementaldecoder
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.tools.output_handles import get_default_output_handle_store

if TYPE_CHECKING:
    from collections.abc import Callable

    from penguin.tools.windows_process_tree import WindowsJob

logger = logging.getLogger(__name__)

DEFAULT_POLL_WAIT_MS = 5_000
MAX_POLL_WAIT_MS = 60_000
MAX_BUFFER_CHARS = 256_000
MAX_LOG_CHARS = 32_000_000
POST_EXIT_DRAIN_SECONDS = 0.1


@dataclass(frozen=True)
class ProcessOutputEvent:
    """One decoded stdout/stderr chunk; sequence numbers begin at one."""

    sequence: int
    stream: str
    text: str
    timestamp: float = field(default_factory=time.time)


@dataclass
class ManagedProcess:
    """State guarded by ``changed``; one worker owns both output pipes."""

    process_id: str
    command: str
    cwd: str
    process: subprocess.Popen[str]
    env_overrides: dict[str, str] = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)
    events: deque[ProcessOutputEvent] = field(default_factory=deque)
    next_sequence: int = 1
    changed: threading.Condition = field(default_factory=threading.Condition)
    reader: threading.Thread | None = None
    reader_done: bool = False
    streams_closed: bool = False
    reader_error: str | None = None
    buffered_chars: int = 0
    log_path: str | None = None
    log_chars: int = 0
    log_truncated: bool = False
    owns_group: bool = False
    stop_reader: threading.Event = field(default_factory=threading.Event)
    cursors: dict[str, int] = field(default_factory=dict)
    replies: OrderedDict[tuple[str, str], dict[str, Any]] = field(
        default_factory=OrderedDict
    )
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    completion_reason: str | None = None
    owner: tuple[str, str] = ("", "agent")
    agent_task_id: str | None = None
    deadline: float | None = None
    on_event: Callable[[str, dict[str, Any]], None] | None = None
    notify_on_complete: bool = False
    notified: bool = False
    last_output_event: float = 0.0
    completion_observed: bool = False
    retired: bool = False
    expected_long_running: bool = False
    log_identity: tuple[int, int] | None = None
    instance_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    log_ref_id: str = field(default_factory=lambda: f"process_{uuid.uuid4().hex}")
    windows_job: WindowsJob | None = None

    def claim_completion_reason(self, reason: str) -> bool:
        """Record why a running process is being ended; the first claim wins."""
        with self.changed:
            if self.completion_reason is not None or self.process.poll() is not None:
                return False
            self.completion_reason = reason
            return True

    def append_output(self, stream: str, text: str) -> None:
        """Append an event while holding ``changed``."""
        self.events.append(ProcessOutputEvent(self.next_sequence, stream, text))
        self.next_sequence += 1
        self.buffered_chars += len(text)

    def status(self) -> str:
        """Keep exit pending until the reader has collected trailing output."""
        if self.process.poll() is None:
            return "running"
        return (
            "draining" if self.reader is not None and not self.reader_done else "exited"
        )


class ProcessRuntime:
    """Own child processes, output logs, and independent consumer cursors.

    Low-level reads default to explicit replay from zero for compatibility.
    Tool callers pass ``since_sequence=None`` to advance their own cursor.
    Logs outlive process cleanup and are capped separately from memory.
    """

    def __init__(
        self,
        *,
        max_events_per_process: int = 10_000,
        log_dir: str | Path | None = None,
        max_processes: int = 128,
    ) -> None:
        self.supervisor_id = uuid.uuid4().hex
        self._processes: dict[str, ManagedProcess] = {}
        self._max_events_per_process = max(1, max_events_per_process)
        self._max_processes = max_processes
        self._lock = threading.RLock()
        self._retired_dir: Path | None = None
        self._log_dir = (
            Path(log_dir)
            if log_dir
            else Path(
                os.environ.get("PENGUIN_WORKSPACE", "~/penguin_workspace")
            ).expanduser()
            / "process-logs"
        )

    def start(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        process_id: str | None = None,
        owner: tuple[str, str] = ("", "agent"),
        agent_task_id: str | None = None,
        stdin: bool = False,
        timeout_seconds: float | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        notify_on_complete: bool = False,
        expected_long_running: bool = False,
    ) -> dict[str, Any]:
        """Start a shell command with optional writable stdin; return a zero cursor."""
        if timeout_seconds is not None and (
            not math.isfinite(timeout_seconds) or timeout_seconds < 0
        ):
            return self._error(
                process_id or "", "timeout_seconds must be finite and nonnegative"
            )
        from penguin.system.tool_environment import (
            build_tool_environment,
            resolve_tool_cwd,
        )

        try:
            resolved_cwd = resolve_tool_cwd(cwd)
            effective_env = build_tool_environment(env)
        except ValueError as exc:
            return self._error(process_id or "", str(exc))
        for key, value in (
            ("TERM", "dumb"),
            ("NO_COLOR", "1"),
            ("RICH_NO_MARKUP", "1"),
        ):
            effective_env.setdefault(key, value)
        resolved_id = process_id or f"proc_{uuid.uuid4().hex[:12]}"
        with self._lock:
            if resolved_id in self._processes:
                return self._error(resolved_id, "process_id_already_exists")
            retired = self.retired_result(resolved_id, owner=owner)
            if retired is not None:
                return retired
            if len(self._processes) >= self._max_processes:
                # Prefer consumed results, but unread completions cannot pin capacity.
                candidates = sorted(
                    self._processes.values(),
                    key=lambda old: (not old.completion_observed, old.started_at),
                )
                for old in candidates:
                    if old.status() != "exited":
                        continue
                    self._retire(old)
                    break
                if len(self._processes) >= self._max_processes:
                    counts = {state: 0 for state in ("running", "draining", "exited")}
                    owned = []
                    now = time.time()
                    for record in self._processes.values():
                        status = record.status()
                        counts[status] += 1
                        if record.owner == owner and status != "exited":
                            owned.append(
                                {
                                    "process_id": record.process_id,
                                    "process_status": status,
                                    "age_seconds": max(0, int(now - record.started_at)),
                                }
                            )
                    result = self._error(resolved_id, "process_limit_reached")
                    result.update(
                        limit=self._max_processes,
                        process_counts=counts,
                        owned_processes=owned,
                    )
                    result["result"] += (
                        f"; limit={self._max_processes}, counts={counts}. "
                        "Wait for active commands to finish or use process_stop on "
                        "an owned command you no longer need. "
                        "Retry only after capacity changes."
                    )
                    if owned:
                        result["result"] += f" Owned active processes: {owned}"
                    logger.warning("Process capacity exhausted: %s", counts)
                    return result
            log_path = None
            try:
                self._log_dir.mkdir(parents=True, exist_ok=True)
                fd, log_path = tempfile.mkstemp(
                    prefix="process-", suffix=".log", dir=self._log_dir
                )
                try:
                    info = os.fstat(fd)
                    log_identity = (info.st_dev, info.st_ino)
                finally:
                    os.close(fd)
                if os.name == "nt":
                    popen_cmd: Any = (
                        f'"{os.environ.get("COMSPEC", "cmd.exe")}" /d /s /c "{command}"'
                    )
                else:
                    from penguin.security.kernel_sandbox import (
                        SANDBOX_ACTIVE_ENV_VAR,
                        KernelSandboxConfig,
                        active_kernel_sandbox_mode,
                        wrap_shell_argv,
                    )

                    base_argv = ["bash", "-c", command]
                    if active_kernel_sandbox_mode() != "off":
                        sandbox_cfg = KernelSandboxConfig.from_env(
                            resolved_cwd,
                            extra_writable_paths=[self._log_dir],
                        )
                        popen_cmd, _sandbox_backend = wrap_shell_argv(
                            base_argv, sandbox_cfg
                        )
                        if _sandbox_backend != "none":
                            effective_env[SANDBOX_ACTIVE_ENV_VAR] = "1"
                    else:
                        popen_cmd = base_argv
                options = {
                    "cwd": resolved_cwd,
                    "stdin": subprocess.PIPE if stdin else subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                    "bufsize": 1,
                }
                windows_job = None
                if os.name == "nt":
                    from penguin.tools.windows_process_tree import start_in_job

                    process, windows_job = start_in_job(
                        popen_cmd, env=effective_env, **options
                    )
                else:
                    process = subprocess.Popen(
                        popen_cmd,
                        env=effective_env,
                        start_new_session=os.name == "posix",
                        **options,
                    )
            except OSError as exc:
                if log_path:
                    Path(log_path).unlink(missing_ok=True)
                return self._error(resolved_id, f"start_failed: {exc}")
            record = ManagedProcess(
                resolved_id,
                command,
                resolved_cwd,
                process,
                env_overrides={key: str(value) for key, value in (env or {}).items()},
                owns_group=os.name == "posix",
                windows_job=windows_job,
                log_path=log_path,
                log_identity=log_identity,
                owner=owner,
                agent_task_id=agent_task_id,
                on_event=on_event,
                notify_on_complete=notify_on_complete,
                expected_long_running=bool(expected_long_running),
                deadline=(
                    time.monotonic() + timeout_seconds
                    if timeout_seconds is not None
                    else None
                ),
            )
            self._processes[resolved_id] = record
            record.reader = threading.Thread(
                target=self._capture,
                args=(record,),
                name=f"penguin-{resolved_id}",
                daemon=True,
            )
            record.reader.start()
            with record.changed:
                # Start delivers no output, even if the worker won the race.
                return self._snapshot(
                    record, output="", since_sequence=0, next_sequence=0
                )

    def status(self, process_id: str) -> dict[str, Any]:
        """Return lifecycle metadata without waiting or consuming output."""
        with self._lock:
            record = self._processes.get(process_id)
            if record is None:
                return self.retired_result(process_id) or self._error(
                    process_id, "unknown_process_id"
                )
            with record.changed:
                return self._snapshot(
                    record,
                    output="",
                    since_sequence=0,
                    next_sequence=record.next_sequence - 1,
                )

    def owned_snapshot(
        self,
        process_id: str,
        *,
        owner: tuple[str, str],
        supervisor_id: str,
        instance_id: str,
        roots: tuple[Path, ...],
    ) -> dict[str, Any] | None:
        """Inspect exactly one live supervisor record, without advancing a cursor.

        Stable request IDs can be replayed across runtimes. Require both
        generation IDs, the owner and a still-authorized working directory.
        Hold the registry lock until the snapshot is complete so retirement
        cannot substitute a different record or an archived receipt.
        """
        if supervisor_id != self.supervisor_id:
            return None
        with self._lock:
            record = self._processes.get(process_id)
            if (
                record is None
                or record.retired
                or record.instance_id != instance_id
                or record.owner != owner
                or not any(Path(record.cwd).is_relative_to(root) for root in roots)
            ):
                return None
            with record.changed:
                payload = self._snapshot(
                    record,
                    output="",
                    since_sequence=0,
                    next_sequence=record.next_sequence - 1,
                )
                payload["output_tail"] = self._tail(record)
                payload["session_id"], payload["agent_id"] = record.owner
                return payload

    @staticmethod
    def _tail(record: ManagedProcess, limit: int = 8192) -> str:
        """Bound work by the visible tail instead of copying every retained event."""
        chunks = []
        for event in reversed(record.events):
            if not limit:
                break
            chunks.append(event.text[-limit:])
            limit -= len(chunks[-1])
        return "".join(reversed(chunks))

    def list_processes(
        self,
        *,
        owner: tuple[str, str] | None = None,
        agent_task_id: str | None = None,
    ) -> dict[str, str]:
        """List process handles by trusted session, agent and originating turn."""
        with self._lock:
            return {
                process_id: record.status()
                for process_id, record in self._processes.items()
                if (owner is None or record.owner == owner)
                and (agent_task_id is None or record.agent_task_id == agent_task_id)
            }

    def _retired_path(self, process_id: str) -> Path | None:
        if self._retired_dir is None:
            return None
        # Hash caller-supplied IDs rather than treating them as filesystem paths.
        return self._retired_dir / (
            hashlib.sha256(process_id.encode()).hexdigest() + ".json"
        )

    def _retire(self, record: ManagedProcess) -> None:
        """Release an exited handle after saving its result and retry receipts."""
        with record.changed:
            if self._retired_dir is None:
                self._retired_dir = Path(
                    tempfile.mkdtemp(prefix="retired-", dir=self._log_dir)
                )
            path = self._retired_path(record.process_id)
            snapshot = self._snapshot(
                record,
                output="",
                since_sequence=0,
                next_sequence=record.next_sequence - 1,
            )
            receipt = {
                "owner": record.owner,
                "snapshot": snapshot,
                "replies": [
                    [list(key), value] for key, value in record.replies.items()
                ],
            }
            # Save before eviction: a failed write must not permit command replay.
            temporary = path.with_suffix(".tmp")
            try:
                temporary.write_text(json.dumps(receipt), encoding="utf-8")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            with record.write_lock:
                if record.process.stdin is not None:
                    record.process.stdin.close()
            if record.windows_job is not None:
                record.windows_job.close()
            del self._processes[record.process_id]
            # A poll waiting on this record now answers from the receipt.
            record.retired = True
            record.changed.notify_all()

    def retired_result(
        self,
        process_id: str,
        *,
        owner: tuple[str, str] | None = None,
        command: str | None = None,
        consumer_id: str = "agent",
        request_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Replay a retired receipt or report expiration with the retained log."""
        path = self._retired_path(process_id)
        if path is None or not path.exists():
            return None
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if owner is not None and tuple(receipt["owner"]) != owner:
            return self._error(process_id, "unknown_process_id")
        snapshot = receipt["snapshot"]
        if command is not None and command != snapshot["command"]:
            return self._error(process_id, "tool_call_id reused with different command")
        if request_id is not None:
            for key, reply in receipt["replies"]:
                if key == [consumer_id, request_id]:
                    return reply
        result = self._error(process_id, "process_result_expired")
        result.update(log_path=snapshot["log_path"], returncode=snapshot["returncode"])
        result["result"] += (
            f"; command exited with returncode={snapshot['returncode']}. "
            f"Read retained output at log_path={snapshot['log_path']}. "
            "The command was not restarted."
        )
        return result

    def poll(
        self,
        process_id: str,
        *,
        since_sequence: int | None = 0,
        max_chars: int = 12_000,
        wait_ms: int = 0,
        consumer_id: str = "agent",
        request_id: str | None = None,
        wait_for_exit: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Wait for new data/exit and return a reusable exclusive cursor.

        Explicit cursors never consume another reader's output. Automatic reads
        commit cursors atomically. Request IDs replay the last 128 responses,
        allowing a transport retry without skipping output. A zero-size read is a peek.
        """
        if not math.isfinite(wait_ms) or not 0 <= wait_ms <= MAX_POLL_WAIT_MS:
            return self._error(process_id, "wait_ms must be between 0 and 60000")
        if max_chars < 0 or (since_sequence is not None and since_sequence < 0):
            return self._error(
                process_id, "output limit and cursor must be nonnegative"
            )
        record = self._processes.get(process_id)
        if record is None:
            return self.retired_result(
                process_id, consumer_id=consumer_id, request_id=request_id
            ) or self._error(process_id, "unknown_process_id")
        started = time.monotonic()
        key = (consumer_id, request_id) if request_id else None
        with record.changed:
            deadline = started + wait_ms / 1000
            while True:
                # Recheck after every wait: another call may have consumed output,
                # completed this same request, or retired the record meanwhile.
                if record.retired:
                    return self.retired_result(
                        process_id, consumer_id=consumer_id, request_id=request_id
                    ) or self._error(process_id, "unknown_process_id")
                if key is not None and key in record.replies:
                    return dict(record.replies[key])
                cursor = (
                    record.cursors.get(consumer_id, 0)
                    if since_sequence is None
                    else since_sequence
                )
                if cursor > record.next_sequence - 1:
                    return self._error(process_id, "cursor_ahead_of_output")
                if record.status() == "exited" or (
                    not wait_for_exit and record.next_sequence - 1 > cursor
                ):
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                record.changed.wait(
                    min(remaining, 0.05) if cancel_event is not None else remaining
                )
            events = [event for event in record.events if event.sequence > cursor]
            output = "".join(f"[{event.stream}] {event.text}" for event in events)
            history_lost = bool(
                record.events and cursor < record.events[0].sequence - 1
            )
            truncated = history_lost or len(output) > max_chars
            output = output[-max_chars:] if max_chars else ""
            next_sequence = record.next_sequence - 1 if max_chars else cursor
            snapshot = self._snapshot(
                record,
                output=output,
                since_sequence=cursor,
                next_sequence=next_sequence,
            )
            snapshot.update(
                truncated=truncated,
                history_lost=history_lost,
                no_new_output=not events,
                waited_ms=round((time.monotonic() - started) * 1000),
            )
            if truncated:
                if record.log_path and record.log_identity:
                    handle = get_default_output_handle_store().register_process_log(
                        record.log_ref_id,
                        owner=record.owner,
                        path=record.log_path,
                        identity=record.log_identity,
                    )
                    snapshot["ref_id"] = handle.ref_id
                    snapshot["result"] += (
                        "\nOutput truncated. Use "
                        f"read_ref(handle='{handle.ref_id}', "
                        "offset=0, limit=4000, grep=...) for retained output."
                    )
                else:
                    snapshot["result"] += (
                        "\nOutput truncated; inspect log_path for retained output."
                    )
            if since_sequence is None and max_chars:
                record.cursors[consumer_id] = next_sequence
            if max_chars and snapshot["process_status"] == "exited":
                record.completion_observed = True
            if key is not None:
                record.replies[key] = dict(snapshot)
                while len(record.replies) > 128:
                    record.replies.popitem(last=False)
            record.changed.notify_all()
            return snapshot

    def remember_request_reply(
        self,
        process_id: str,
        *,
        consumer_id: str,
        request_id: str | None,
        reply: dict[str, Any],
    ) -> None:
        """Record a final reply under ``(consumer_id, request_id)`` for retry replay."""
        if request_id is None:
            return
        record = self._processes.get(process_id)
        if record is None:
            return
        with record.changed:
            record.replies[(consumer_id, request_id)] = dict(reply)
            while len(record.replies) > 128:
                record.replies.popitem(last=False)

    def write_stdin(
        self,
        process_id: str,
        text: str,
        *,
        timeout_ms: int = 1000,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Write bounded, cancellable input and report bytes accepted by the pipe."""
        if not math.isfinite(timeout_ms) or not 0 < timeout_ms <= 60_000:
            return self._error(process_id, "timeout_ms must be between 1 and 60000")
        record = self._processes.get(process_id)
        if record is None:
            return self._error(process_id, "unknown_process_id")
        payload = text.encode("utf-8")
        written = 0
        deadline = time.monotonic() + timeout_ms / 1000
        acquired = False
        error = None
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    error = "stdin_write_cancelled"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    error = "stdin_write_timeout"
                    break
                if not acquired:
                    acquired = record.write_lock.acquire(timeout=min(remaining, 0.05))
                    if not acquired:
                        continue
                if record.process.poll() is not None:
                    error = "process_not_running"
                    break
                if record.process.stdin is None:
                    error = "stdin_unavailable"
                    break
                if written == len(payload):
                    break
                fd = record.process.stdin.fileno()
                if os.name == "nt":
                    from penguin.tools.windows_pipes import set_nonblocking

                    set_nonblocking(fd)
                else:
                    os.set_blocking(fd, False)
                try:
                    # Small chunks bound work between cancellation checks. All
                    # stdin writes use the raw descriptor; no text buffer is used.
                    written += os.write(fd, payload[written : written + 4096])
                except OSError as exc:
                    if not isinstance(exc, BlockingIOError) and not (
                        os.name == "nt" and exc.errno == errno.ENOSPC
                    ):
                        raise
                    if os.name == "nt":
                        time.sleep(min(remaining, 0.02))
                    else:
                        with selectors.DefaultSelector() as selector:
                            selector.register(fd, selectors.EVENT_WRITE)
                            selector.select(timeout=min(remaining, 0.05))
        except (OSError, ValueError) as exc:
            error = f"stdin_write_failed: {exc}"
        finally:
            if acquired:
                record.write_lock.release()
        with record.changed:
            result = self._snapshot(
                record, output="", since_sequence=0, next_sequence=0
            )
        result.update(
            bytes_written=written,
            bytes_total=len(payload),
            bytes_remaining=len(payload) - written,
        )
        if error is not None:
            result.update(status="error", error=error)
            result["result"] += (
                f"\n{error}: accepted {written}/{len(payload)} UTF-8 bytes. "
                "Do not resend the entire input: accepted bytes cannot be undone."
            )
        return result

    def _signal(self, record: ManagedProcess, mode: str) -> None:
        try:
            if record.windows_job is not None:
                record.windows_job.observe_children(record.process)
                if mode == "interrupt" and record.process.poll() is None:
                    try:
                        record.process.send_signal(signal.CTRL_BREAK_EVENT)
                        return
                    except OSError:
                        # A headless host may not have a shared console.
                        logger.debug("No Windows console for Ctrl+Break", exc_info=True)
                record.windows_job.terminate()
            elif record.owns_group:
                if record.process.returncode is not None and _pid_in_use(
                    record.process.pid
                ):
                    # Penguin reaped the shell and another program now has its
                    # pid, so the group id may name that program's group.
                    return
                os.killpg(
                    record.process.pid,
                    {"interrupt": signal.SIGINT, "kill": signal.SIGKILL}.get(
                        mode, signal.SIGTERM
                    ),
                )
            elif record.process.poll() is None:
                if mode == "interrupt":
                    record.process.send_signal(signal.SIGINT)
                elif mode == "kill":
                    record.process.kill()
                else:
                    record.process.terminate()
        except ProcessLookupError:
            pass  # A concurrent exit has already accomplished cancellation.

    def stop(
        self, process_id: str, *, mode: str = "terminate", timeout: float = 2.0
    ) -> dict[str, Any]:
        """Signal the process group, escalate, and preserve its final output."""
        record = self._processes.get(process_id)
        if record is None:
            return self._error(process_id, "unknown_process_id")
        if (
            mode not in {"terminate", "interrupt", "kill"}
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            return self._error(process_id, "invalid stop mode or timeout")
        record.claim_completion_reason("cancelled")
        self._signal(record, mode)
        try:
            record.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._signal(record, "kill")
            record.process.wait(timeout=max(timeout, 0.1))
        # The shell may exit before descendants which ignored SIGTERM.
        self._signal(record, "kill")
        record.owns_group = False
        if record.reader is not None:
            record.reader.join(timeout=max(timeout, 0.2))
        return self.poll(process_id)

    def cleanup(
        self, *, mode: str = "terminate", timeout: float = 2.0
    ) -> dict[str, Any]:
        """Stop all owned groups, close pipes and retire every record.

        Stops run without the runtime lock, so other calls are not held up by
        a slow stop. Retired records keep their receipts, so a retried start
        with the same process id is not run again. Logs stay on disk.
        """
        stopped: list[str] = []
        removed: list[str] = []
        errors: dict[str, str] = {}
        with self._lock:
            records = list(self._processes.values())
        for record in records:
            process_id = record.process_id
            was_running = record.process.poll() is None
            try:
                self.stop(process_id, mode=mode, timeout=timeout)
                if was_running:
                    stopped.append(process_id)
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors[process_id] = str(exc)
                logger.exception("Process cleanup failed: %s", process_id)
            finally:
                record.stop_reader.set()
                if record.reader is not None:
                    record.reader.join(timeout=1)
                for stream in ("stdout", "stderr"):
                    pipe = getattr(record.process, stream)
                    if pipe is not None:
                        pipe.close()
        with self._lock:
            for record in records:
                if self._processes.get(record.process_id) is not record:
                    continue
                try:
                    self._retire(record)
                except OSError as exc:
                    # Keep the record: without a receipt, start would rerun it.
                    errors[record.process_id] = f"receipt_not_saved: {exc}"
                    logger.exception("Process receipt failed: %s", record.process_id)
                    continue
                removed.append(record.process_id)
        return {
            "action": "process_cleanup",
            "status": "error" if errors else "completed",
            "result": (
                f"stopped={len(stopped)} removed={len(removed)} errors={len(errors)}"
            ),
            "stopped": stopped,
            "removed": removed,
            "errors": errors,
        }

    def _capture(self, record: ManagedProcess) -> None:
        """Drain both pipes fairly, including a bounded grace period after exit."""
        decoders = {
            stream: getincrementaldecoder("utf-8")("replace")
            for stream in ("stdout", "stderr")
        }
        exit_deadline = None
        try:
            if os.name == "nt":
                from penguin.tools.windows_pipes import PipeSelector

                selector_factory = partial(PipeSelector, record.stop_reader)
            else:
                selector_factory = selectors.DefaultSelector
            with (
                selector_factory() as selector,
                open(record.log_path, "a", encoding="utf-8") as log,
            ):
                for stream in decoders:
                    pipe = getattr(record.process, stream)
                    if os.name != "nt":
                        os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, stream)
                while not record.stop_reader.is_set():
                    if (
                        record.deadline is not None
                        and time.monotonic() >= record.deadline
                        and record.process.poll() is None
                    ):
                        record.claim_completion_reason("timeout")
                        self._signal(record, "kill")
                        record.deadline = None
                    if record.process.poll() is not None:
                        if exit_deadline is None:
                            exit_deadline = time.monotonic() + POST_EXIT_DRAIN_SECONDS
                        if not selector.get_map() or time.monotonic() >= exit_deadline:
                            break
                    for key, _ in selector.select(0.02):
                        try:
                            chunk = os.read(key.fd, 4096)
                        except BlockingIOError:
                            continue
                        text = decoders[key.data].decode(chunk, final=not chunk)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        if text:
                            with record.changed:
                                record.append_output(key.data, text)
                                while (
                                    len(record.events) > self._max_events_per_process
                                    or record.buffered_chars > MAX_BUFFER_CHARS
                                ):
                                    record.buffered_chars -= len(
                                        record.events.popleft().text
                                    )
                                available = max(0, MAX_LOG_CHARS - record.log_chars)
                                retained = text[:available]
                                log.write(retained)
                                log.flush()
                                record.log_chars += len(retained)
                                record.log_truncated |= len(retained) < len(text)
                                record.changed.notify_all()
                            if time.monotonic() - record.last_output_event >= 0.1:
                                record.last_output_event = time.monotonic()
                                self._emit(record, "output")
                record.streams_closed = not selector.get_map()
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            logger.exception("Process capture failed: %s", record.process_id)
            record.reader_error = str(exc)
            try:
                self._signal(record, "kill")
                record.process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                logger.exception("Unable to stop process after capture failure")
        finally:
            for stream in ("stdout", "stderr"):
                pipe = getattr(record.process, stream)
                if pipe is not None:
                    pipe.close()
            with record.changed:
                record.reader_done = True
                record.changed.notify_all()
            self._emit(record, "output")
            self.enable_notifications(
                record.process_id, enabled=record.notify_on_complete
            )

    def enable_notifications(self, process_id: str, *, enabled: bool = True) -> None:
        """Arm one completion event, including completion racing with yield."""
        record = self._processes.get(process_id)
        if record is None:
            return
        with record.changed:
            record.notify_on_complete = enabled
            if (
                not enabled
                or not record.reader_done
                or record.notified
                or record.process.poll() is None
            ):
                return
            record.notified = True
        self._emit(record, "completed")

    def _emit(self, record: ManagedProcess, kind: str) -> None:
        if record.on_event is None:
            return
        with record.changed:
            payload = self._snapshot(
                record,
                output="",
                since_sequence=0,
                next_sequence=record.next_sequence - 1,
            )
            payload["output_tail"] = self._tail(record)
            payload["session_id"], payload["agent_id"] = record.owner
        try:
            record.on_event(kind, payload)
        except Exception:
            logger.exception("Process event callback failed: %s", record.process_id)

    def _snapshot(
        self,
        record: ManagedProcess,
        *,
        output: str,
        since_sequence: int,
        next_sequence: int,
    ) -> dict[str, Any]:
        status = record.status()
        returncode = record.process.poll()
        error = record.reader_error
        if record.completion_reason == "timeout":
            error = "timeout"
        elif (
            status == "exited"
            and returncode not in (0, None)
            and record.completion_reason != "cancelled"
        ):
            error = error or "command_failed"
        result = (
            f"process_id={record.process_id} status={status} "
            f"returncode={returncode} next_sequence={next_sequence} "
            f"reason={record.completion_reason or status}"
        )
        if output:
            result += f"\n{output}"
        else:
            result += (
                "\nNo new output."
                if status != "exited"
                else "\nProcess finished; no new output."
            )
        result += f"\nlog_path={record.log_path}"
        if record.log_truncated:
            result += "\nRetained log reached its size limit."
        if record.reader_error:
            result += f"\nOutput capture failed: {record.reader_error}"
        return {
            "action": "process",
            "status": "error" if error else "completed",
            "result": result,
            "process_id": record.process_id,
            "process_supervisor_id": self.supervisor_id,
            "process_instance_id": record.instance_id,
            "process_status": status,
            "returncode": returncode,
            "command": record.command,
            "cwd": record.cwd,
            "env_keys": sorted(record.env_overrides),
            "started_at": record.started_at,
            "since_sequence": since_sequence,
            "next_sequence": next_sequence,
            "output": output,
            "log_path": record.log_path,
            "log_truncated": record.log_truncated,
            "streams_closed": record.streams_closed,
            "reader_error": record.reader_error,
            "error": error,
            "expected_long_running": record.expected_long_running,
            "completion_reason": record.completion_reason
            or ("exited" if status == "exited" else None),
        }

    def get_process_info(
        self, process_id: str, *, max_output_chars: int = 2000
    ) -> dict[str, Any] | None:
        """Inspect a running or recently exited process without consuming output."""
        with self._lock:
            record = self._processes.get(process_id)
        if record is None:
            return None
        with record.changed:
            chunks = [f"[{ev.stream}] {ev.text}" for ev in list(record.events)[-40:]]
            recent = "".join(chunks)
            if len(recent) > max_output_chars:
                recent = recent[-max_output_chars:]
            return {
                "process_id": record.process_id,
                "command": record.command,
                "cwd": record.cwd,
                "status": record.status(),
                "expected_long_running": record.expected_long_running,
                "elapsed_seconds": round(max(0.0, time.time() - record.started_at), 2),
                "recent_output": recent,
                "log_path": record.log_path,
            }

    def _error(self, process_id: str, error: str) -> dict[str, Any]:
        return {
            "action": "process",
            "status": "error",
            "result": error,
            "error": error,
            "process_id": process_id,
        }


def _pid_in_use(pid: int) -> bool:
    """Return whether some process currently has ``pid``."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


__all__ = ["ManagedProcess", "ProcessOutputEvent", "ProcessRuntime"]
