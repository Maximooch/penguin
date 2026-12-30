"""Authorize managed shell launches before allocating logs or starting children."""

from __future__ import annotations

import os
import shutil
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.memory.access import private_agent
from penguin.security.archive_policy import archive_protection_enabled, restricted_actor
from penguin.security.kernel_sandbox import (
    SANDBOX_ACTIVE_ENV_VAR,
    KernelSandboxConfig,
    active_kernel_sandbox_mode,
    build_bwrap_argv,
    build_seatbelt_profile,
)
from penguin.system.execution_context import get_current_execution_context_dict
from penguin.system.tool_environment import build_tool_environment
from penguin.tools.core.file_reads import pin_posix_directory

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["CommandDenied", "ProcessLaunch", "prepare_process_launch"]


class CommandDenied(PermissionError):
    """A requested command has no supported safe host execution path."""


_NO_BACKEND = (
    "Protected shell unavailable. Use scoped file tools or a Linux host with "
    "bubblewrap supporting descriptor mounts and user namespaces."
)
_WRONG_ROOT = (
    "Protected shell requires a separate authorized project checkout outside "
    "the data workspace. Use scoped file tools for archive access."
)


def _trusted_backend(*, readonly: bool) -> str:
    """Never resolve the kernel wrapper using a caller's search path."""
    if os.environ.get(SANDBOX_ACTIVE_ENV_VAR) == "1":
        raise CommandDenied("Nested protected shell denied. Use scoped file tools.")
    if sys.platform.startswith("linux"):
        name = "bwrap"
    elif sys.platform == "darwin" and not readonly:
        name = "sandbox-exec"
    else:
        raise CommandDenied(_NO_BACKEND)
    found = shutil.which(name, path=os.defpath)
    if found:
        binary = Path(found).resolve(strict=True)
        for component in (binary, *binary.parents):
            info = component.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise CommandDenied(_NO_BACKEND)
        return str(binary)
    raise CommandDenied(_NO_BACKEND)


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _check_directory(
    manager: Any, directory: Path, logs: Path, *, readonly: bool
) -> os.stat_result:
    """The checkout grant must predate the model's requested cwd."""
    current = get_current_execution_context_dict()
    workspace = os.environ.get("PENGUIN_WORKSPACE")
    if not workspace:
        from penguin.config import get_workspace_root

        workspace = str(get_workspace_root())
    workspaces = {
        Path(value).expanduser().resolve()
        for value in (
            workspace,
            getattr(manager, "workspace_root", None),
            current.get("workspace_root"),
        )
        if value
    }
    project = current.get("project_root") or getattr(manager, "project_root", None)
    if readonly and not project:
        raise CommandDenied(_WRONG_ROOT)
    if project and not directory.is_relative_to(Path(project).expanduser().resolve()):
        raise CommandDenied(_WRONG_ROOT)
    allowed = current.get("allowed_roots")
    if allowed is not None and not any(
        directory.is_relative_to(Path(root).expanduser().resolve()) for root in allowed
    ):
        raise CommandDenied(_WRONG_ROOT)
    if not directory.is_absolute() or any(ord(c) < 32 for c in str(directory)):
        raise CommandDenied(_WRONG_ROOT)
    protected = {Path.home().resolve() / ".config" / "penguin"}
    for root in workspaces:
        archive = root / "conversations"
        protected.update((archive, archive.resolve()))
        if readonly and _overlaps(directory, root):
            raise CommandDenied(_WRONG_ROOT)
    if any(
        _overlaps(directory, path) or logs.resolve().is_relative_to(path)
        for path in protected
    ):
        raise CommandDenied(_WRONG_ROOT)
    return directory.stat(follow_symlinks=False)


def _readonly_argv(binary: str, fd: int, shell: list[str]) -> list[str]:
    """Use a new root with system executables and one read-only checkout."""
    argv = [
        binary,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--cap-drop",
        "ALL",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]
    for path in ("/bin", "/lib", "/lib64", "/usr/bin", "/usr/lib", "/usr/lib64"):
        if Path(path).is_dir():
            argv.extend(("--ro-bind", path, path))
    argv.extend(
        ("--ro-bind-fd", str(fd), "/project", "--chdir", "/project", "--", *shell)
    )
    return argv


@dataclass(frozen=True, repr=False)
class ProcessLaunch:
    """Plan the child environment and keep the checked directory pinned through exec."""

    command: str
    environment: dict[str, str]
    backend: str | None = None
    config: KernelSandboxConfig | None = None
    identity: os.stat_result | None = None
    readonly: bool = False

    @contextmanager
    def arguments(self) -> Iterator[tuple[list[str] | str, tuple[int, ...]]]:
        """Resolve the existing local shell or require an actual kernel wrapper."""
        if self.backend is None or self.config is None:
            if os.name == "nt":
                yield (
                    f'"{os.environ.get("COMSPEC", "cmd.exe")}" '
                    f'/d /s /c "{self.command}"',
                    (),
                )
            else:
                yield (["bash", "-c", self.command], ())
            return
        config = self.config
        shell = ["/bin/bash", "--noprofile", "--norc", "-c", self.command]
        with pin_posix_directory(config.workspace_root) as descriptor:
            if self.identity is None or not os.path.samestat(
                self.identity, os.fstat(descriptor)
            ):
                raise CommandDenied(_WRONG_ROOT)
            if self.readonly:
                yield _readonly_argv(self.backend, descriptor, shell), (descriptor,)
            elif sys.platform.startswith("linux"):
                argv = build_bwrap_argv(shell, config, workspace_fd=descriptor)
                argv[0] = self.backend
                yield argv, (descriptor,)
            else:
                profile = build_seatbelt_profile(config)
                yield [self.backend, "-p", profile, *shell], ()


def prepare_process_launch(
    manager: Any,
    command: str,
    directory: Path,
    logs: Path,
    overrides: dict[str, str] | None,
    owner: tuple[str, str],
    task_id: str | None,
) -> ProcessLaunch:
    """Do not let a child or tool-provided environment relax process policy."""
    core = getattr(manager, "_core", None)
    if (
        restricted_actor(manager)
        or private_agent(core, owner[1], owner[0])
        or (task_id and core is None)
    ):
        raise CommandDenied(
            "Host commands unavailable to isolated agents. Use scoped file tools."
        )
    mode = active_kernel_sandbox_mode()
    readonly = archive_protection_enabled()
    if not readonly and mode == "off":
        return ProcessLaunch(command, build_tool_environment(overrides))
    if overrides:
        raise CommandDenied("Protected shell does not accept environment overrides.")
    try:
        backend = _trusted_backend(readonly=readonly)
        identity = _check_directory(manager, directory, logs, readonly=readonly)
    except CommandDenied:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise CommandDenied(_WRONG_ROOT) from exc
    config = KernelSandboxConfig(
        mode="strict" if readonly else mode,
        workspace_root=directory,
        allow_network=not readonly and mode != "strict",
        private_temp=True,
    )
    environment = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "HOME": "/nonexistent",
        SANDBOX_ACTIVE_ENV_VAR: "1",
    }
    return ProcessLaunch(command, environment, backend, config, identity, readonly)
