"""Immutable filesystem roots owned by the current execution scope."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from penguin.system.execution_context import get_current_execution_context

__all__ = [
    "active_read_filter",
    "enforce_execution_path",
    "execution_roots",
    "persisted_roots",
    "restrict_file_reads",
]

_ReadFilter = Callable[[Path], bool]
_READ_FILTER: ContextVar[_ReadFilter | None] = ContextVar(
    "file_read_filter", default=None
)


def active_read_filter() -> _ReadFilter | None:
    """Return any additional transport restrictions on file inspection."""
    return _READ_FILTER.get()


@contextmanager
def restrict_file_reads(allowed: _ReadFilter) -> Iterator[None]:
    """Narrow direct and discovered paths for an inspection-only transport."""
    inherited = active_read_filter()

    def both(path: Path) -> bool:
        return (inherited is None or inherited(path)) and allowed(path)

    token = _READ_FILTER.set(both)
    try:
        yield
    finally:
        _READ_FILTER.reset(token)


def persisted_roots(value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or len(value) > 34:
        raise ValueError("Invalid persisted execution roots")
    if any(
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or str(Path(path).resolve()) != path
        or not Path(path).is_dir()
        for path in value
    ):
        raise ValueError("Persisted execution roots are not canonical directories")
    return tuple(value)


def execution_roots() -> tuple[Path, ...] | None:
    context = get_current_execution_context()
    if context is None or context.allowed_roots is None:
        return None
    # These are already canonical roots, not paths to resolve again after a
    # directory is replaced by a symlink during an active turn.
    roots = tuple(Path(path) for path in context.allowed_roots)
    if any(not root.is_absolute() for root in roots):
        raise ValueError("Execution roots must be absolute")
    return roots


def enforce_execution_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    roots = execution_roots()
    if roots is not None and not any(resolved.is_relative_to(root) for root in roots):
        raise ValueError(
            f"Path is outside this execution's authorized roots: {resolved}"
        )
    allowed = active_read_filter()
    if allowed is not None and not allowed(resolved):
        raise ValueError("Path denied by the file inspection policy")
    return resolved
