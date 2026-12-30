"""Windows Job Object ownership for a managed shell and all its descendants."""

from __future__ import annotations

import ctypes
import logging
import subprocess
import threading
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


class WindowsJob:
    """Retain ownership independently of the shell's PID and exit status."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._observed: set[psutil.Process] = set()
        handle = _kernel.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle
        self._release = weakref.finalize(self, _kernel.CloseHandle, handle)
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

    def observe_children(self, process: subprocess.Popen[str]) -> None:
        """Remember live descendants that Windows may activate outside a job.

        A packaged executable such as Microsoft Store Python can go through
        an OS broker. Retain creation-checked identities before the shell dies.
        """
        with self._lock:
            if not self._release.alive or process.poll() is not None:
                return
            try:
                root = psutil.Process(process.pid)
                self._observed.update(root.children(recursive=True))
            except psutil.NoSuchProcess:
                return
            except psutil.Error:
                logger.warning("Could not inspect Windows descendants", exc_info=True)

    def terminate(self) -> None:
        """End every descendant once, even if the shell has already exited."""
        with self._lock:
            if not self._release.alive:
                return
            try:
                if not _kernel.TerminateJobObject(self._handle, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                self._release()
            failures = []
            for child in self._observed:
                try:
                    if child.is_running():
                        child.kill()
                except psutil.NoSuchProcess:
                    continue
                except psutil.Error as exc:
                    failures.append(str(exc))
            _, alive = psutil.wait_procs(self._observed, timeout=2)
            self._observed.clear()
            if alive or failures:
                raise OSError(
                    f"Windows cleanup incomplete: {len(alive)} survivors, "
                    f"{len(failures)} termination errors"
                )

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
