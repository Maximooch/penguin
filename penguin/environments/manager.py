"""Local and worktree lifecycle coordination with fail-closed ownership checks."""

from __future__ import annotations

import asyncio
import os
import re
import socket
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.environments.models import (
    CheckoutReview,
    EnvironmentConflict,
    EnvironmentFailure,
    EnvironmentStatus as State,
    ExecutionEnvironment,
)
from penguin.environments.store import EnvironmentStore, identity
from penguin.environments.worktrees import GitWorktrees
from penguin.security.scoped_paths import enforce_execution_path
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.tool_environment import restricted_tool_environment

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

__all__ = ["EnvironmentManager", "active_environment", "workspace_for"]

_ACTIVE: ContextVar[ExecutionEnvironment | None] = ContextVar(
    "active_environment", default=None
)
_BUSY = {State.PENDING, State.SPAWNING, State.CONNECTING, State.RUNNING, State.STOPPING}


def _host() -> str:
    name = socket.gethostname()
    if os.name == "posix":
        try:
            return f"{name}/{os.readlink('/proc/self/ns/pid')}"
        except OSError:
            pass
    return name


def _owner() -> dict[str, Any]:
    return {"owner_host": _host(), "owner_pid": os.getpid()}


def _owner_exited(environment: ExecutionEnvironment) -> bool:
    pid = environment.owner_pid
    if (
        environment.owner_host != _host()
        or type(pid) is not int
        or not 0 < pid < 2**31
        or pid == os.getpid()
    ):
        return False
    if os.name == "nt":
        import psutil

        try:
            return not psutil.pid_exists(pid)
        except (OSError, psutil.Error):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def active_environment() -> ExecutionEnvironment | None:
    """Read the current trusted environment without accepting task metadata."""
    return _ACTIVE.get()


def workspace_for(core: Any) -> Path:
    """Resolve the workspace belonging to this runtime, independently of tool cwd."""
    workspace = getattr(
        getattr(core, "conversation_manager", None), "workspace_path", None
    )
    if not workspace:
        workspace = getattr(getattr(core, "config", None), "workspace_path", None)
    if not isinstance(workspace, (str, Path)) or not Path(workspace).is_absolute():
        raise EnvironmentFailure("Runtime workspace unavailable")
    return Path(workspace).resolve()


def _authorize(source: Path, *, worktree: bool) -> ExecutionEnvironment | None:
    context = get_current_execution_context()
    parent = active_environment()
    if context and context.allowed_roots is not None:
        try:
            enforce_execution_path(source)
        except (ValueError, OSError) as exc:
            raise EnvironmentConflict("Source is outside the calling scope") from exc
        if worktree and not (
            parent
            and parent.provider == "worktree"
            and parent.directory == str(source)
            and context.allowed_roots == (parent.directory,)
        ):
            raise EnvironmentConflict("Scoped requests cannot provision another root")
    if (
        worktree
        and context
        and (context.agent_mode == "plan" or context.permission_mode == "read_only")
    ):
        raise EnvironmentConflict("A read-only caller cannot create a worktree")
    return parent


class EnvironmentManager:
    """Provide standalone storage, verified execution scopes and retained handoffs."""

    def __init__(self, workspace: Path, *, home: Path | None = None) -> None:
        self.store = EnvironmentStore(workspace, home=home)
        self.git = GitWorktrees(self.store)

    def create(
        self,
        directory: Path,
        *,
        provider: str = "local",
        runtime_binding: str | None = None,
    ) -> ExecutionEnvironment:
        """Capture a local directory or provision a sibling at committed HEAD."""
        if provider not in {"local", "worktree"}:
            raise EnvironmentFailure("Unsupported execution provider")
        directory = directory.expanduser().absolute()
        identity(directory)
        if self.store.directory.is_relative_to(directory):
            raise EnvironmentFailure("Environment controls must be outside the project")
        isolated = provider == "worktree"
        parent = _authorize(directory, worktree=isolated)
        self.store.prepare()
        key = f"env_{uuid4().hex}"
        target = self.store.checkout_path(key) if isolated else directory
        source = directory
        if parent and isolated and parent.provider == "worktree":
            if self.store.get(parent.environment_id) != parent or directory != Path(
                parent.directory
            ):
                raise EnvironmentConflict("Parent worktree is no longer active")
            self.git.verify(parent)
            # The child remains reviewable even after its parent is stopped.
            source = Path(parent.source)
        now = time.time()
        record = ExecutionEnvironment(
            environment_id=key,
            provider=provider,
            source=str(source),
            directory=str(target),
            source_identity=identity(source),
            created_at=now,
            updated_at=now,
            parent_environment_id=parent.environment_id if parent else None,
            runtime_binding=runtime_binding,
            status=State.PENDING,
            **_owner(),
        )
        self.store.add(record)
        try:
            record = self.store.transition(record, State.SPAWNING)
            if isolated:
                commit, dirty = self.git.inspect_source(directory)
                self.git.create(replace(record, base_commit=commit, source_dirty=dirty))
                record = self.store.transition(
                    record,
                    State.CONNECTING,
                    base_commit=commit,
                    source_dirty=dirty,
                )
            else:
                record = self.store.transition(record, State.CONNECTING)
            signature = self.git.verify(record) if isolated else None
            return self.store.transition(
                record,
                State.READY,
                owner_pid=None,
                owner_host=None,
                directory_identity=identity(target),
                git_identity=signature,
                review=CheckoutReview(inspected=isolated),
            )
        except (EnvironmentFailure, OSError, ValueError) as exc:
            self.store.transition(
                record,
                State.FAILED,
                reason="provision_failed",
                owner_host=None,
                owner_pid=None,
            )
            raise EnvironmentFailure(
                f"Unable to provision {key}. Inspect its retained state."
            ) from exc

    def _verify(self, record: ExecutionEnvironment) -> None:
        if (
            not record.directory_identity
            or identity(Path(record.directory)) != record.directory_identity
        ):
            raise EnvironmentFailure("Execution directory was replaced")
        if record.provider == "worktree":
            if not record.git_identity:
                raise EnvironmentFailure("Missing worktree provenance")
            self.git.verify(record)

    def recover(self, environment_id: str) -> ExecutionEnvironment:
        """Mark a crashed owner's checkout stale without resuming its task."""
        record = self.store.get(environment_id)
        if record.status in _BUSY and _owner_exited(record):
            return self.store.transition(
                record,
                State.STALE,
                reason="owner_exited",
                owner_pid=None,
                owner_host=None,
                run_id=None,
            )
        return record

    def reconnect(self, environment_id: str) -> ExecutionEnvironment:
        """Explicitly inspect and reuse a stale but still verified directory."""
        record = self.recover(environment_id)
        if record.status != State.STALE:
            raise EnvironmentConflict("Only a stale environment can be reconnected")
        self._verify(record)
        record = self.store.transition(record, State.CONNECTING, **_owner())
        try:
            review, _ = self._review(record)
        except (EnvironmentFailure, OSError, ValueError):
            self.store.transition(
                record,
                State.STALE,
                reason="inspection_failed",
                owner_pid=None,
                owner_host=None,
            )
            raise
        return self.store.transition(
            record,
            State.READY,
            review=review,
            reason=None,
            owner_pid=None,
            owner_host=None,
        )

    def _review(
        self, record: ExecutionEnvironment
    ) -> tuple[CheckoutReview, dict[str, Any]]:
        if record.provider == "worktree":
            return self.git.review(record)
        self._verify(record)
        return CheckoutReview(), {}

    def handoff(self, environment_id: str) -> dict[str, Any]:
        """Return a local, bounded inventory while leaving the checkout untouched."""
        record = self.store.get(environment_id)
        if record.removed or record.status in _BUSY:
            raise EnvironmentConflict("Environment is unavailable for review")
        review, details = self._review(record)
        return {**record.local_view(), **details, "review": review.view()}

    def verify_ready(
        self, environment_id: str, *, runtime_binding: str | None = None
    ) -> ExecutionEnvironment:
        """Verify checkout provenance and the immutable child runtime, if any."""
        record = self.store.get(environment_id)
        if record.runtime_binding != runtime_binding:
            raise EnvironmentConflict("Checkout belongs to a different runtime")
        if record.status != State.READY:
            raise EnvironmentConflict("Environment is not ready")
        try:
            self._verify(record)
        except (EnvironmentFailure, OSError, ValueError):
            self.store.transition(record, State.STALE, reason="inspection_failed")
            raise
        return record

    def acquire(
        self, environment_id: str, run_id: str, *, runtime_binding: str | None = None
    ) -> ExecutionEnvironment:
        """Claim exactly one healthy checkout for a trusted run identifier."""
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", run_id):
            raise EnvironmentFailure("Invalid environment run identifier")
        record = self.verify_ready(environment_id, runtime_binding=runtime_binding)
        return self.store.transition(record, State.RUNNING, run_id=run_id, **_owner())

    def release(self, lease: ExecutionEnvironment) -> ExecutionEnvironment:
        """Keep work on success, failure, cancellation and inspection errors."""
        if (
            lease.status != State.RUNNING
            or lease.owner_pid != os.getpid()
            or lease.owner_host != _host()
        ):
            raise EnvironmentConflict("Environment belongs to another run")
        try:
            review, _ = self._review(lease)
        except (EnvironmentFailure, OSError, ValueError):
            return self.store.transition(
                lease,
                State.STALE,
                reason="inspection_failed",
                run_id=None,
                owner_pid=None,
                owner_host=None,
            )
        return self.store.transition(
            lease,
            State.READY,
            review=review,
            reason=None,
            run_id=None,
            owner_pid=None,
            owner_host=None,
        )

    def _claim_scoped(
        self, environment_id: str, run_id: str, runtime_binding: str | None = None
    ) -> ExecutionEnvironment:
        prior = get_current_execution_context()
        record = self.store.get(environment_id)
        if prior and prior.allowed_roots is not None:
            active = active_environment()
            child = active and record.parent_environment_id == active.environment_id
            if not (child and prior.allowed_roots == (active.directory,)):
                try:
                    enforce_execution_path(Path(record.directory))
                except (OSError, ValueError) as exc:
                    raise EnvironmentConflict(
                        "Checkout is outside the calling scope"
                    ) from exc
        if runtime_binding is None:
            return self.acquire(environment_id, run_id)
        return self.acquire(environment_id, run_id, runtime_binding=runtime_binding)

    @contextmanager
    def _bind(self, lease: ExecutionEnvironment) -> Iterator[ExecutionEnvironment]:
        token = _ACTIVE.set(lease)
        try:
            context = replace(
                get_current_execution_context() or ExecutionContext(),
                directory=lease.directory,
                project_root=lease.directory,
                workspace_root=lease.directory,
                request_id=lease.run_id,
                allowed_roots=(lease.directory,),
            )
            with execution_context_scope(context), restricted_tool_environment():
                yield lease
        finally:
            _ACTIVE.reset(token)

    @contextmanager
    def execution(
        self, environment_id: str, run_id: str
    ) -> Iterator[ExecutionEnvironment]:
        """Bind paths and credentials without changing process-global state."""
        lease = self._claim_scoped(environment_id, run_id)
        try:
            with self._bind(lease):
                yield lease
        finally:
            self.release(lease)

    @asynccontextmanager
    async def async_execution(
        self, environment_id: str, run_id: str, *, runtime_binding: str | None = None
    ) -> AsyncIterator[ExecutionEnvironment]:
        """Offload Git I/O and settle ownership even when a waiter is cancelled."""
        claim = asyncio.create_task(
            asyncio.to_thread(
                self._claim_scoped, environment_id, run_id, runtime_binding
            )
        )
        try:
            lease = await asyncio.shield(claim)
        except asyncio.CancelledError:
            lease = await claim
            await asyncio.to_thread(self.release, lease)
            raise
        try:
            with self._bind(lease):
                yield lease
        finally:
            release = asyncio.create_task(asyncio.to_thread(self.release, lease))
            try:
                await asyncio.shield(release)
            except asyncio.CancelledError:
                await release
                raise

    def stop(
        self, environment_id: str, *, remove: bool = False
    ) -> ExecutionEnvironment:
        """Stop and retain by default. Removal requires an explicit clean handoff."""
        record = self.recover(environment_id)
        if record.status in _BUSY:
            raise EnvironmentConflict("Environment still has a live owner")
        if record.removed or (record.status == State.STOPPED and not remove):
            return record
        if not remove:
            return self.store.transition(record, State.STOPPED)
        if record.provider != "worktree" or not record.git_identity:
            raise EnvironmentConflict("Cleanup only applies to managed worktrees")
        review, _ = self._review(record)
        if not review.clean:
            raise EnvironmentConflict(
                "Keep this checkout for review. It contains local work"
            )
        stopping = self.store.transition(
            record, State.STOPPING, review=review, **_owner()
        )
        try:
            self.git.remove(stopping)
        except (EnvironmentFailure, OSError, ValueError):
            self.store.transition(
                stopping,
                State.STALE,
                owner_pid=None,
                owner_host=None,
                reason="cleanup_failed",
            )
            raise
        return self.store.transition(
            stopping,
            State.STOPPED,
            owner_pid=None,
            owner_host=None,
            removed=True,
            reason=None,
        )
