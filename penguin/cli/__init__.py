"""Lazy access to Penguin's command line application."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typer import Typer

__all__ = ["PenguinCLI", "cli_app", "get_cli_app", "journal_command"]


def get_cli_app() -> Typer | None:
    """Return the Typer application if its display dependencies are installed."""
    try:
        from .cli import app
    except ModuleNotFoundError as exc:
        if exc.name not in {"typer", "rich"}:
            raise
        return None
    return app


class PenguinCLI:
    """Programmatic access to the Typer commands."""

    def __init__(self) -> None:
        """Load the same application used by the command dispatcher."""
        self.app = get_cli_app()
        if self.app is None:
            raise ImportError("Penguin CLI dependencies are unavailable")

    def run(self, args: list[str] | None = None) -> Any:
        """Run a Typer invocation, including its standard exit handling."""
        return self.app(args=[] if args is None else args)


def __getattr__(name: str) -> object:
    """Load optional commands only on explicit access."""
    if name == "cli_app":
        app = get_cli_app()
        if app is None:
            raise AttributeError("Penguin CLI dependencies are unavailable")
        return app
    if name == "journal_command":
        from .journal_commands import journal_command

        return journal_command
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """List command entry points without loading the CLI."""
    return sorted(set(globals()) | set(__all__))
