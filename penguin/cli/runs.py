"""Local, model-free Run inspection and operator decisions."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import typer
from pydantic import ValidationError

from penguin.daemon.state import Layout, resolve_workspace, workspace_environment

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.project.manager import ProjectManager

__all__ = ["runs_app"]

runs_app = typer.Typer(
    help="Inspect Runs, reconcile uncertain actions and review verified results.",
    no_args_is_help=True,
)


@runs_app.callback()
def workspace(ctx: typer.Context, workspace: str | None = None) -> None:
    """Open an existing Penguin workspace without starting a model or daemon."""
    layout = Layout.for_workspace(resolve_workspace(workspace))
    ctx.obj = layout.workspace
    ctx.with_resource(workspace_environment(layout))


@contextmanager
def _local(ctx: typer.Context) -> Iterator[ProjectManager]:
    from penguin.project import ProjectManager
    from penguin.project.exceptions import ProjectError, TaskError
    from penguin.runtime.attempts import require_local_operator

    try:
        require_local_operator()
        if not Path(ctx.obj, "projects.db").is_file():
            raise ValueError("No projects.db in this workspace. Check --workspace.")
        yield ProjectManager(ctx.obj)
    except typer.Exit:
        raise
    except ValidationError as exc:
        typer.echo("Invalid check file. Verify each check's type and fields.", err=True)
        raise typer.Exit(1) from exc
    except (ProjectError, TaskError, ValueError, OSError, RuntimeError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def _print(value: Any) -> None:
    typer.echo(json.dumps(value, indent=2, allow_nan=False))


def _show(manager: ProjectManager, run_id: str, private: bool = False) -> None:
    result = manager.runs.completion(run_id)
    if result is None:
        raise ValueError("Unknown Run in this workspace")
    payload = result.public_view()
    if private:
        payload["checks"] = [c.model_dump() for c in result.acceptance.checks]
    _print(payload)


@runs_app.command("list")
def recent(
    ctx: typer.Context,
    task_id: str | None = None,
    project_id: str | None = None,
    status: str | None = None,
    needs_attention: bool = typer.Option(
        False, "--needs-attention", help="Only action holds and queued checks."
    ),
    limit: int = typer.Option(50, min=1, max=500),
) -> None:
    """Find recent Runs, including earlier attempts with outstanding actions."""
    with _local(ctx) as manager:
        records = manager.runs.list(
            task_id=task_id,
            project_id=project_id,
            status=status,
            needs_attention=needs_attention,
            limit=limit,
        )
        _print([record.to_dict() for record in records])


@runs_app.command()
def show(
    ctx: typer.Context,
    run_id: str,
    private: bool = typer.Option(
        False, "--private", help="Include criteria and test names."
    ),
) -> None:
    """Show execution, current evidence, review, delivery and outstanding actions."""
    with _local(ctx) as manager:
        _show(manager, run_id, private)


@runs_app.command()
def actions(
    ctx: typer.Context,
    run_id: str,
    offset: int = typer.Option(0, min=0, max=2**63 - 1),
    limit: int = typer.Option(100, min=1, max=500),
) -> None:
    """Inspect durable intents, receipts and reconciliation decisions."""
    with _local(ctx) as manager:
        if not manager.runs.get(run_id):
            raise ValueError("Unknown Run in this workspace")
        rows = manager.runs.actions(run_id, offset=offset, limit=limit)
        _print([asdict(row) for row in rows])


@runs_app.command()
def resolve(
    ctx: typer.Context,
    run_id: str,
    operation_id: str,
    outcome: Literal["applied", "not_applied"] = typer.Option(..., "--outcome"),
    proof: str = typer.Option(
        ..., "--proof", help="Reference to independent evidence."
    ),
) -> None:
    """Record a confirmed outcome. Leave uncertain actions on hold."""
    with _local(ctx) as manager:
        action = manager.runs.resolve_action(run_id, operation_id, outcome, proof=proof)
        _print(asdict(action))


@runs_app.command()
def compare_files(
    ctx: typer.Context,
    run_id: str,
    operation_id: str,
    root: Path = typer.Option(..., "--root", exists=True, file_okay=False),
) -> None:
    """Compare a held edit with disk. A full after-state match confirms application."""
    with _local(ctx) as manager:
        rows = manager.runs.reconcile_files(run_id, operation_id, root=root)
        _print([asdict(row) for row in rows])
        if any(row.state != "after" for row in rows):
            raise typer.Exit(1)


@runs_app.command()
def approve_checks(ctx: typer.Context, task_id: str, plan: Path) -> None:
    """Pin a trusted JSON check file outside worker roots before the first claim."""
    from penguin.runtime.verification_plans import approve_checks_file

    with _local(ctx) as manager:
        identity = approve_checks_file(manager.storage, task_id, plan)
        _print({"task_id": task_id, "plan_id": identity})


@runs_app.command()
def verify(ctx: typer.Context, run_id: str) -> None:
    """Run approved checks. Code checks execute trusted project code locally."""
    with _local(ctx) as manager:
        result = manager.runs.verify(run_id)
        _show(manager, run_id)
        if result.status != "verified":
            raise typer.Exit(1)


@runs_app.command()
def submit(ctx: typer.Context, run_id: str) -> None:
    """Submit a verified result for human review without repeating the work."""
    from penguin.runtime.submissions import submit_verified_run

    with _local(ctx) as manager:
        submit_verified_run(manager, run_id)
        _show(manager, run_id)


@runs_app.command()
def approve(
    ctx: typer.Context, run_id: str, reviewer: str = typer.Option(..., "--reviewer")
) -> None:
    """Record human approval of this exact submission after a freshness check."""
    from penguin.runtime.submissions import approve_submission

    with _local(ctx) as manager:
        approve_submission(manager, run_id, reviewer)
        _show(manager, run_id)
