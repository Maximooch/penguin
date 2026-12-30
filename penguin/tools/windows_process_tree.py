"""Windows Job Object ownership for a managed shell and all its descendants."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import threading
import time
import weakref
from ctypes import wintypes
from typing import Any

import psutil

__all__ = ["WindowsJob", "start_in_job"]

logger = logging.getLogger(__name__)

_CREATE_SUSPENDED = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_THREAD_QUERY_LIMITED_INFORMATION = 0x0800
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_RESUME_FAILED = 0xFFFFFFFF
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_ERROR_INVALID_PARAMETER = 87


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_ulonglong * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel.CreateJobObjectW.restype = wintypes.HANDLE
_kernel.SetInformationJobObject.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.POINTER(_ExtendedLimits),
    wintypes.DWORD,
]
_kernel.SetInformationJobObject.restype = wintypes.BOOL
_kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel.AssignProcessToJobObject.restype = wintypes.BOOL
_kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel.TerminateJobObject.restype = wintypes.BOOL
_kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel.OpenProcess.restype = wintypes.HANDLE
_kernel.GetProcessId.argtypes = [wintypes.HANDLE]
_kernel.GetProcessId.restype = wintypes.DWORD
_kernel.IsProcessInJob.argtypes = [
    wintypes.HANDLE,
    wintypes.HANDLE,
    ctypes.POINTER(wintypes.BOOL),
]
_kernel.IsProcessInJob.restype = wintypes.BOOL
_kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel.TerminateProcess.restype = wintypes.BOOL
_kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel.WaitForSingleObject.restype = wintypes.DWORD
_kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel.OpenThread.restype = wintypes.HANDLE
_kernel.GetProcessIdOfThread.argtypes = [wintypes.HANDLE]
_kernel.GetProcessIdOfThread.restype = wintypes.DWORD
_kernel.ResumeThread.argtypes = [wintypes.HANDLE]
_kernel.ResumeThread.restype = wintypes.DWORD
_kernel.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel.CloseHandle.restype = wintypes.BOOL


def _resume_primary_thread(process: subprocess.Popen[str]) -> None:
    """Reopen the initial suspended thread after Popen closes its thread handle."""
    try:
        threads = psutil.Process(process.pid).threads()
    except psutil.Error as exc:
        raise OSError("Cannot inspect the suspended Windows shell") from exc
    if len(threads) != 1:
        raise OSError("Cannot identify the suspended Windows shell's primary thread")
    thread = _kernel.OpenThread(
        _THREAD_SUSPEND_RESUME | _THREAD_QUERY_LIMITED_INFORMATION, False, threads[0].id
    )
    if not thread:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if _kernel.GetProcessIdOfThread(thread) != process.pid:
            raise OSError("Suspended shell thread no longer belongs to the process")
        previous = _kernel.ResumeThread(thread)
        if previous == _RESUME_FAILED:
            raise ctypes.WinError(ctypes.get_last_error())
        if previous != 1:
            raise OSError(f"Unexpected initial Windows shell suspend count: {previous}")
    finally:
        _kernel.CloseHandle(thread)


def _in_job(handle: int, job: int) -> bool:
    assigned = wintypes.BOOL()
    if not _kernel.IsProcessInJob(handle, job, ctypes.byref(assigned)):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(assigned.value)


def _pin_broker_child(
    job: int, root: psutil.Process, candidate: psutil.Process
) -> int | None:
    """Retain only a live descendant outside the job with verified ancestry.

    A snapshot of parent PIDs can be stale by the time we inspect it. Pin
    the target first, then verify both its creation identity and a fresh
    parent chain. Never perform a destructive operation by numeric PID.
    """
    if candidate.pid in {root.pid, os.getpid()}:
        return None
    handle = _kernel.OpenProcess(
        _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE,
        False,
        candidate.pid,
    )
    if not handle:
        error = ctypes.get_last_error()
        if error == _ERROR_INVALID_PARAMETER:
            return None  # The process already exited.
        raise ctypes.WinError(error)
    retained = False
    try:
        if _in_job(handle, job):
            return None  # The native job owns termination of this process.
        current = psutil.Process(candidate.pid)
        if (
            current != candidate
            or root not in current.parents()
            or not root.is_running()
            or _kernel.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT
        ):
            return None
        retained = True
        return handle
    finally:
        if not retained:
            _kernel.CloseHandle(handle)


def _close_job(job: int, children: dict[int, int]) -> None:
    """Close all retained handles even on daemon transfer or finalization."""
    _kernel.CloseHandle(job)
    for handle in children.values():
        _kernel.CloseHandle(handle)
    children.clear()


def _stop_broker_children(children: dict[int, int]) -> None:
    """Wait within a shared deadline for handle-bound termination."""
    for handle in children.values():
        if _kernel.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT:
            # A process that just exited may reject termination. Judge the
            # outcome using the retained object's final signaled state.
            _kernel.TerminateProcess(handle, 1)
    deadline = time.monotonic() + 2
    survivors = 0
    for handle in children.values():
        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        if _kernel.WaitForSingleObject(handle, remaining_ms) != _WAIT_OBJECT_0:
            survivors += 1
    if survivors:
        raise OSError(f"Windows cleanup incomplete: {survivors} surviving processes")


class WindowsJob:
    """Retain ownership independently of the shell's PID and exit status."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._observed: dict[int, int] = {}
        self._launcher: int | None = None
        handle = _kernel.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle
        self._release = weakref.finalize(self, _close_job, handle, self._observed)
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _kernel.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process: subprocess.Popen[str]) -> None:
        """Nest under any host job. Never request permission to break away."""
        # Use Popen's retained creation handle, so a PID lookup cannot attach
        # an unrelated process even if a host terminates the suspended shell.
        if not _kernel.AssignProcessToJobObject(self._handle, int(process._handle)):
            error = ctypes.WinError(ctypes.get_last_error())
            raise OSError(
                f"Cannot assign shell to a Windows Job Object: {error}"
            ) from error

        self._launcher = int(process._handle)

    def observe_children(self, process: subprocess.Popen[str]) -> None:
        """Pin descendants activated through an out-of-job Windows broker."""
        with self._lock:
            if (
                not self._release.alive
                or self._launcher is None
                or process.poll() is not None
                or int(process._handle) != self._launcher
                or _kernel.GetProcessId(self._launcher) != process.pid
                or _kernel.WaitForSingleObject(self._launcher, 0) != _WAIT_TIMEOUT
            ):
                return
            try:
                if not _in_job(self._launcher, self._handle):
                    return
                root = psutil.Process(process.pid)
                candidates = root.children(recursive=True)
            except psutil.NoSuchProcess:
                return
            except (OSError, psutil.Error):
                logger.warning("Could not inspect Windows descendants", exc_info=True)
                return
            for child in candidates:
                if child.pid in self._observed:
                    continue
                try:
                    handle = _pin_broker_child(self._handle, root, child)
                except psutil.NoSuchProcess:
                    continue
                except (OSError, psutil.Error):
                    logger.warning(
                        "Could not retain a Windows descendant", exc_info=True
                    )
                    continue
                if handle is not None:
                    self._observed[child.pid] = handle

    def terminate(self) -> None:
        """End every descendant once, even if the shell has already exited."""
        with self._lock:
            if not self._release.alive:
                return
            try:
                if not _kernel.TerminateJobObject(self._handle, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
                _stop_broker_children(self._observed)
            finally:
                self._release()

    def release_daemon(self) -> None:
        """Keep an explicitly started daemon alive after its launcher exits.

        Normal tool and navigation jobs always retain kill-on-close. Only an
        acknowledged browser startup may transfer lifetime to the daemon owner.
        """
        with self._lock:
            if not self._release.alive:
                raise OSError("The daemon launcher job has already been retired")
            limits = _ExtendedLimits()
            if not _kernel.SetInformationJobObject(
                self._handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            self._release()

    def close(self) -> None:
        """Release the final handle on retirement, also ending any survivors."""
        with self._lock:
            self._release()


def start_in_job(
    command: str | list[str], *, env: dict[str, str], **kwargs: Any
) -> tuple[subprocess.Popen[str], WindowsJob]:
    """Assign a suspended shell before it can start any child processes."""
    job = WindowsJob()
    process = None
    try:
        process = subprocess.Popen(
            command,
            env=env,
            creationflags=(
                subprocess.CREATE_NEW_PROCESS_GROUP
                | _CREATE_SUSPENDED
                | kwargs.pop("creationflags", 0)
            ),
            **kwargs,
        )
        job.assign(process)
        _resume_primary_thread(process)
        return process, job
    except BaseException:
        job.close()
        if process is not None:
            # Assignment may itself have failed. Reap the original handle in
            # either case and close every pipe before reporting start_failed.
            with process:
                process.kill()
        raise
