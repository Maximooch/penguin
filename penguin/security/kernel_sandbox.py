"""Kernel-level workspace sandboxing for shell/process tool execution.

Wraps ``ProcessRuntime`` child commands with OS-enforced filesystem and
network confinement:

- **macOS:** ``sandbox-exec`` (Seatbelt) profile denying writes outside the
  workspace root and temp directories, with optional ``deny network-outbound``.
- **Linux:** ``bwrap`` (bubblewrap) read-only root mount with read-write bind
  mounts restricted to the workspace root and temp directories, plus optional
  ``--unshare-net``.

Controlled via ``PENGUIN_KERNEL_SANDBOX``:
- ``off`` (default): no kernel wrapper (existing behavior).
- ``workspace``: allow reads everywhere, restrict writes to workspace + tmp.
- ``strict``: restrict writes to workspace + tmp AND deny outbound network.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "SANDBOX_ACTIVE_ENV_VAR",
    "KernelSandboxBackend",
    "KernelSandboxConfig",
    "KernelSandboxMode",
    "active_kernel_sandbox_mode",
    "build_bwrap_argv",
    "build_seatbelt_profile",
    "detect_kernel_sandbox_backend",
    "wrap_shell_argv",
]

SANDBOX_ACTIVE_ENV_VAR = "PENGUIN_IN_KERNEL_SANDBOX"

KernelSandboxMode = Literal["off", "workspace", "strict"]
KernelSandboxBackend = Literal["sandbox-exec", "bwrap", "none"]


def active_kernel_sandbox_mode() -> KernelSandboxMode:
    """Return active kernel sandbox mode from ``PENGUIN_KERNEL_SANDBOX``."""
    raw = os.getenv("PENGUIN_KERNEL_SANDBOX", "off").strip().lower()
    if raw in {"strict", "offline", "no-net", "nonet"}:
        return "strict"
    if raw in {"workspace", "on", "true", "1", "yes"}:
        return "workspace"
    if raw in {"off", "false", "0", "no", ""}:
        return "off"
    # A malformed isolation request may never lower the protection level.
    return "strict"


def detect_kernel_sandbox_backend(
    *, platform: str | None = None
) -> KernelSandboxBackend:
    """Detect available OS sandbox binary for the current platform."""
    plat = (platform or sys.platform).lower()
    if plat == "darwin":
        if shutil.which("sandbox-exec"):
            return "sandbox-exec"
        return "none"
    if plat.startswith("linux"):
        if shutil.which("bwrap"):
            return "bwrap"
        return "none"
    return "none"


@dataclass(frozen=True)
class KernelSandboxConfig:
    """Confinement parameters for one sandboxed subprocess launch."""

    mode: KernelSandboxMode = "off"
    workspace_root: Path = field(default_factory=Path.cwd)
    extra_writable_paths: tuple[Path, ...] = ()
    allow_network: bool = True
    private_temp: bool = False

    @classmethod
    def from_env(
        cls,
        workspace_root: str | Path,
        *,
        extra_writable_paths: Sequence[str | Path] = (),
    ) -> KernelSandboxConfig:
        mode = active_kernel_sandbox_mode()
        root = Path(workspace_root).expanduser().resolve()
        extras = tuple(
            Path(p).expanduser().resolve() for p in extra_writable_paths if p
        )
        return cls(
            mode=mode,
            workspace_root=root,
            extra_writable_paths=extras,
            allow_network=(mode != "strict"),
        )


def _escape_seatbelt_path(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


def _writable_roots(config: KernelSandboxConfig) -> list[Path]:
    candidates: list[Path] = [config.workspace_root]
    if not config.private_temp:
        candidates[0] = candidates[0].expanduser().resolve()
        candidates.extend(
            (
                Path(tempfile.gettempdir()).expanduser().resolve(),
                Path("/tmp"),
                Path("/private/tmp"),
            )
        )
    candidates.extend(p.expanduser().resolve() for p in config.extra_writable_paths)
    seen: set[str] = set()
    unique: list[Path] = []
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def build_seatbelt_profile(config: KernelSandboxConfig) -> str:
    """Build a macOS Seatbelt (``sandbox-exec -p``) policy string."""
    lines = [
        "(version 1)",
        "(allow default)",
        '(deny file-write* (subpath "/"))',
        '(allow file-write* (literal "/dev/null") (literal "/dev/tty") '
        '(literal "/dev/dtracehelper"))',
    ]
    for root in _writable_roots(config):
        escaped = _escape_seatbelt_path(root)
        lines.append(f'(allow file-write* (subpath "{escaped}"))')
    if not config.allow_network:
        lines.append("(deny network-outbound)")
        lines.append('(allow network-outbound (local ip "localhost:*"))')
    return "\n".join(lines)


def build_bwrap_argv(
    shell_argv: Sequence[str],
    config: KernelSandboxConfig,
    *,
    workspace_fd: int | None = None,
) -> list[str]:
    """Build a Linux ``bwrap`` invocation wrapping ``shell_argv``."""
    argv: list[str] = [
        "bwrap",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    if config.private_temp:
        argv.extend(["--unshare-pid", "--new-session", "--tmpfs", "/tmp"])
    if workspace_fd is not None:
        argv.extend(["--bind-fd", str(workspace_fd), str(config.workspace_root)])
    else:
        for root in _writable_roots(config):
            if not root.exists():
                continue
            text = str(root)
            argv.extend(["--bind", text, text])
    if not config.allow_network:
        argv.append("--unshare-net")
    argv.append("--")
    argv.extend(shell_argv)
    return argv


def wrap_shell_argv(
    shell_argv: Sequence[str],
    config: KernelSandboxConfig,
    *,
    backend: KernelSandboxBackend | None = None,
) -> tuple[list[str], KernelSandboxBackend]:
    """Wrap ``shell_argv`` with the OS sandbox when enabled and available.

    Returns ``(effective_argv, applied_backend)``.
    """
    if config.mode == "off":
        return list(shell_argv), "none"
    chosen = backend or detect_kernel_sandbox_backend()
    if chosen == "sandbox-exec":
        if os.getenv(SANDBOX_ACTIVE_ENV_VAR) == "1":
            # macOS Seatbelt forbids nested sandbox_apply (exit 71); already confined.
            return list(shell_argv), "none"
        profile = build_seatbelt_profile(config)
        return ["sandbox-exec", "-p", profile, *shell_argv], "sandbox-exec"
    if chosen == "bwrap":
        return build_bwrap_argv(shell_argv, config), "bwrap"
    return list(shell_argv), "none"
