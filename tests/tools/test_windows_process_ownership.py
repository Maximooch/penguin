"""Check fallback ownership with synthetic handles and no real processes."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows job contract")


@dataclass
class _Process:
    pid: int
    created: int
    ancestry: list[_Process] = field(default_factory=list, compare=False)
    snapshot: list[_Process] = field(default_factory=list, compare=False)
    alive: bool = field(default=True, compare=False)

    def children(self, *, recursive: bool) -> list[_Process]:
        assert recursive
        return self.snapshot

    def parents(self) -> list[_Process]:
        return self.ancestry

    def is_running(self) -> bool:
        return self.alive


class _Kernel:
    """Allow observations of fake handles, never an actual PID operation."""

    def __init__(self) -> None:
        self.jobs = {700}
        self.opened: list[int] = []
        self.closed: list[int] = []
        self.stopped: list[int] = []
        self.terminated: list[int] = []
        self.finished: set[int] = set()
        self.stubborn = False

    def CreateJobObjectW(self, *_args: Any) -> int:
        return 55

    def SetInformationJobObject(self, *_args: Any) -> bool:
        return True

    def AssignProcessToJobObject(self, job: int, launcher: int) -> bool:
        assert (job, launcher) == (55, 700)
        return True

    def OpenProcess(self, _rights: int, inherit: bool, pid: int) -> int:
        assert not inherit
        self.opened.append(pid)
        return 900 + len(self.opened)

    def GetProcessId(self, handle: int) -> int:
        assert handle == 700
        return 100001

    def IsProcessInJob(self, handle: int, job: int, flag: Any) -> bool:
        assert job == 55
        flag._obj.value = handle in self.jobs
        return True

    def TerminateJobObject(self, job: int, _exitcode: int) -> bool:
        self.stopped.append(job)
        return True

    def TerminateProcess(self, handle: int, _exitcode: int) -> bool:
        self.terminated.append(handle)
        if not self.stubborn:
            self.finished.add(handle)
        return not self.stubborn

    def WaitForSingleObject(self, handle: int, _timeout: int) -> int:
        return 0 if handle in self.finished else 258

    def CloseHandle(self, handle: int) -> bool:
        assert handle not in self.closed
        self.closed.append(handle)
        return True


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from penguin.tools import windows_process_tree as tree

    kernel = _Kernel()
    root = _Process(100001, 1)
    child = _Process(100002, 2, ancestry=[root])
    root.snapshot.append(child)
    current = {root.pid: root, child.pid: child}
    monkeypatch.setattr(tree, "_kernel", kernel)
    monkeypatch.setattr(tree, "psutil", SimpleNamespace(Process=current.__getitem__))
    launcher = SimpleNamespace(pid=root.pid, _handle=700, poll=lambda: None)
    job = tree.WindowsJob()
    job.assign(launcher)
    return SimpleNamespace(
        root=root,
        child=child,
        current=current,
        launcher=launcher,
        job=job,
        kernel=kernel,
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "reused_child",
        "stale_parent",
        "reused_parent",
        "gone_parent",
        "gone_child",
        "in_job",
        "foreign_launch",
        "forged_pid",
        "exited_launch",
        "not_assigned",
        "self",
    ],
)
def test_unverified_process_never_receives_fallback_termination(
    fake: SimpleNamespace, scenario: str
) -> None:
    if scenario == "reused_child":
        fake.current[fake.child.pid] = _Process(fake.child.pid, 3, [fake.root])
    elif scenario == "stale_parent":
        fake.child.ancestry.clear()
    elif scenario == "reused_parent":
        fake.child.ancestry[:] = [_Process(fake.root.pid, 0)]
    elif scenario == "gone_parent":
        fake.root.alive = False
    elif scenario == "gone_child":
        fake.kernel.finished.add(901)
    elif scenario == "in_job":
        fake.kernel.jobs.add(901)
    elif scenario == "foreign_launch":
        fake.launcher._handle = 701
    elif scenario == "forged_pid":
        fake.launcher.pid = 100003
    elif scenario == "exited_launch":
        fake.kernel.finished.add(700)
    elif scenario == "not_assigned":
        fake.kernel.jobs.clear()
    else:
        fake.child.pid = os.getpid()
    fake.job.observe_children(fake.launcher)
    fake.job.terminate()
    assert fake.kernel.stopped == [55]
    assert fake.kernel.terminated == []
    assert sorted(fake.kernel.closed) == ([55, 901] if fake.kernel.opened else [55])


def test_termination_uses_pinned_handle_after_pid_reuse(fake: SimpleNamespace) -> None:
    fake.job.observe_children(fake.launcher)
    fake.job.observe_children(fake.launcher)
    fake.current.clear()
    fake.job.terminate()
    fake.job.terminate()
    fake.job.close()
    assert fake.kernel.opened == [fake.child.pid]
    assert fake.kernel.stopped == [55]
    assert fake.kernel.terminated == [901]
    assert fake.kernel.closed == [55, 901]


def test_failed_termination_still_releases_all_handles(fake: SimpleNamespace) -> None:
    fake.kernel.stubborn = True
    fake.job.observe_children(fake.launcher)
    with pytest.raises(OSError, match="1 surviving"):
        fake.job.terminate()
    assert fake.kernel.closed == [55, 901]


def test_transferred_daemon_closes_handles_without_killing(
    fake: SimpleNamespace,
) -> None:
    fake.job.observe_children(fake.launcher)
    fake.job.release_daemon()
    fake.job.terminate()
    assert fake.kernel.stopped == fake.kernel.terminated == []
    assert fake.kernel.closed == [55, 901]
