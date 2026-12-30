"""Compatibility names and readers for the managed process supervisor."""

from __future__ import annotations

import asyncio
import threading
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.tools.process_runtime import ProcessRuntime

__all__ = ["ProcessManager", "ProcessReader"]

_Owner = tuple[str, str]
_Handle = tuple[_Owner, str]


def _owner() -> _Owner:
    from penguin.system.execution_context import get_current_execution_context_dict
    from penguin.tools.process_tools import process_owner

    return process_owner(get_current_execution_context_dict())


@dataclass(eq=False, repr=False)
class ProcessReader:
    """A bounded attachment to one supervised process, usable across event loops."""

    _runtime: ProcessRuntime
    _id: str
    _owner: _Owner
    _closed: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _pending: bytes = b""

    def close(self) -> None:
        """Detach this reader without closing the child's stdin."""
        self._closed.set()

    def _receive(self, size: int, command: str | None = None) -> bytes:
        if self._owner != _owner():
            raise PermissionError("This process belongs to another request.")
        with self._lock:
            if self._closed.is_set() or size == 0:
                return b""
            if command is not None:
                result = self._runtime.write_stdin(
                    self._id, command + "\n", cancel_event=self._closed
                )
                if result.get("status") == "error":
                    raise BrokenPipeError("Could not deliver the command.")
            if not self._pending:
                reply = self._runtime.poll(
                    self._id,
                    since_sequence=None,
                    wait_ms=5000,
                    consumer_id="notebook",
                    cancel_event=self._closed,
                )
                self._pending = (
                    (reply.get("output") or "")
                    .removeprefix("[stdout] ")
                    .encode("utf-8")
                )
            if self._closed.is_set():
                return b""
            length = len(self._pending) if size < 0 else size
            chunk, self._pending = self._pending[:length], self._pending[length:]
            return chunk

    async def read(self, size: int = -1) -> bytes:
        """Read the next available output, waiting for at most five seconds."""
        return await asyncio.to_thread(self._receive, size)


class ProcessManager:
    """Preserve Penguin's async named-process API over one ProcessRuntime.

    Names are private to the current session and agent. The supervisor issues
    internal handles so a reused name cannot attach to an earlier generation.
    """

    def __init__(self, *, log_dir: Path | None = None) -> None:
        from penguin.tools.process_runtime import ProcessRuntime

        self._runtime = ProcessRuntime(log_dir=log_dir)
        self._lock = threading.RLock()
        self._handles: dict[_Handle, str] = {}
        self._readers: dict[_Handle, ProcessReader] = {}
        self._cleanup = weakref.finalize(self, self._runtime.cleanup)

    def _start(self, name: str, command: str) -> str:
        from penguin.system.execution_context import get_current_execution_context

        if not name.strip() or not command.strip():
            raise ValueError("Process name and command are required.")
        owner = _owner()
        key = owner, name
        context = get_current_execution_context()
        with self._lock:
            if not self._cleanup.alive:
                raise RuntimeError("Process manager closed.")
            previous = self._handles.get(key)
            if previous and self._runtime.status(previous).get("process_status") in {
                "running",
                "draining",
            }:
                return f"Process '{name}' is already running"
            record = self._runtime.start(
                command,
                owner=owner,
                cwd=context.directory if context else None,
                stdin=True,
            )
            if not record.get("process_instance_id"):
                return f"Error starting process '{name}'"
            reader = self._readers.pop(key, None)
            if reader is not None:
                reader.close()
            self._handles[key] = record["process_id"]
            return f"Process '{name}' started"

    async def start_process(self, name: str, command: str) -> str:
        """Start a named shell using the execution environment's cwd and policy."""
        return await asyncio.to_thread(self._start, name, command)

    def _stop(self, name: str) -> str:
        key = _owner(), name
        with self._lock:
            handle = self._handles.get(key)
            if handle is None:
                return f"Process '{name}' not found"
            reader = self._readers.pop(key, None)
            if reader is not None:
                reader.close()
            self._runtime.stop(handle)
            del self._handles[key]
            return f"Process '{name}' stopped"

    async def stop_process(self, name: str) -> str:
        """Signal and drain the owned process off the event loop."""
        return await asyncio.to_thread(self._stop, name)

    def _status(self, name: str) -> str:
        key = _owner(), name
        with self._lock:
            handle = self._handles.get(key)
            if handle is None:
                return f"Process '{name}' not found"
            status = self._runtime.status(handle)
        if status.get("process_status") in {"running", "draining"}:
            return f"Process '{name}' is running"
        return (
            f"Process '{name}' has exited with return code {status.get('returncode')}"
        )

    async def get_process_status(self, name: str) -> str:
        """Return non-consuming status without exposing other owners."""
        return await asyncio.to_thread(self._status, name)

    def _list(self) -> dict[str, str]:
        owner = _owner()
        with self._lock:
            states = self._runtime.list_processes(owner=owner)
            return {
                name: "Running"
                if states.get(handle) in {"running", "draining"}
                else "Exited"
                for (scope, name), handle in self._handles.items()
                if scope == owner
            }

    async def list_processes(self) -> dict[str, str]:
        """Return the current owner's names only."""
        return await asyncio.to_thread(self._list)

    def _attach(self, name: str) -> ProcessReader | None:
        owner = _owner()
        key = owner, name
        with self._lock:
            handle = self._handles.get(key)
            if (
                not handle
                or self._runtime.status(handle).get("process_status") != "running"
            ):
                return None
            return self._readers.setdefault(
                key, ProcessReader(self._runtime, handle, owner)
            )

    async def enter_process(self, name: str) -> ProcessReader | None:
        """Attach immediately, including to a silent interactive child."""
        return await asyncio.to_thread(self._attach, name)

    def _send(self, name: str, command: str) -> str:
        with self._lock:
            reader = self._readers.get((_owner(), name))
        if reader is None:
            return f"Not connected to process '{name}'"
        try:
            data = reader._receive(-1, command)
        except BrokenPipeError:
            return f"Error sending command to process '{name}'"
        return (
            data.decode("utf-8", errors="replace")
            if data
            else "Command sent, but no response received (timeout)"
        )

    async def send_command(self, name: str, command: str) -> str:
        """Write a line once and wait for bounded output."""
        return await asyncio.to_thread(self._send, name, command)

    def _detach(self, name: str) -> str:
        with self._lock:
            reader = self._readers.pop((_owner(), name), None)
            if reader is None:
                return f"Not connected to process '{name}'"
            reader.close()
            return f"Exited process '{name}'"

    async def exit_process(self, name: str) -> str:
        """Leave an attachment without terminating the managed child."""
        return await asyncio.to_thread(self._detach, name)

    async def close(self) -> None:
        """Release all owned groups on manager shutdown, including detached ones."""

        def shutdown() -> None:
            with self._lock:
                for reader in self._readers.values():
                    reader.close()
                self._readers.clear()
                self._handles.clear()
                self._cleanup()

        await asyncio.to_thread(shutdown)
