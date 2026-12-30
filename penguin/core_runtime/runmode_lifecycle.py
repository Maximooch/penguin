"""RunMode lifecycle helpers for :mod:`penguin.core`."""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from penguin.utils.errors import RunModeBusyError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.project.claims import FirstTask

__all__ = ["in_runmode_run", "start_run_mode"]

# Marks the RunMode run's own execution (inherited by tasks it starts), so its
# event sink receives only that run's output, not other sessions'.
_RUNMODE_RUN: ContextVar[object | None] = ContextVar("runmode_run", default=None)


def in_runmode_run(owner: Any) -> bool:
    """Return whether the caller runs inside ``owner``'s active RunMode run."""
    run_id = getattr(owner, "_runmode_run_id", None)
    return run_id is not None and _RUNMODE_RUN.get() is run_id


async def start_run_mode(
    owner: Any,
    *,
    name: str | None = None,
    description: str | None = None,
    context: dict[str, Any] | None = None,
    continuous: bool = False,
    time_limit: int | None = None,
    mode_type: str = "task",
    stream_callback_for_cli: Callable[[str], Awaitable[None]] | None = None,
    ui_update_callback_for_cli: Callable[[], Awaitable[None]] | None = None,
    websocket_event_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    first_task: FirstTask | None = None,
    run_mode_factory: Callable[..., Any],
    log_error: Callable[..., None],
    logger: Any,
) -> dict[str, Any]:
    """Start and clean up RunMode against a core-like owner.

    Raises:
        RunModeBusyError: Another RunMode is still running on this owner. Its
            callbacks and state are left untouched.
    """
    if getattr(owner, "_runmode_active", False):
        raise RunModeBusyError(
            "RunMode is already running; stop it or wait for it to finish"
        )
    owner._ui_update_callback = ui_update_callback_for_cli
    # The run's own event sink; set here, after the busy check, and cleared
    # by this run's cleanup, so another caller can never take it over.
    owner._temp_ws_callback = websocket_event_callback
    owner._runmode_stream_callback = owner._prepare_runmode_stream_callback(
        stream_callback_for_cli
    )
    owner._runmode_active = True
    owner.current_runmode_status_summary = "Starting RunMode..."
    run_id = object()
    owner._runmode_run_id = run_id
    run_token = _RUNMODE_RUN.set(run_id)

    run_mode = None
    try:
        run_mode = run_mode_factory(
            owner,
            time_limit=time_limit,
            event_callback=owner._handle_run_mode_event,
        )
        owner.run_mode = run_mode
        # A free-form web prompt has no authorized project queue to continue
        # through. Keep one scoped attempt even if a matching title is created.
        ad_hoc = first_task is not None and first_task.task_id is None
        owner._continuous_mode = continuous and not ad_hoc

        project_id = (
            (context or {}).get("project_id") if mode_type == "project" else None
        )
        if mode_type == "project" and not project_id:
            raise ValueError("Project execution requires an existing project ID")
        selection = {"first_task": first_task} if first_task else {}
        if ad_hoc and continuous:
            return await run_mode.start(
                name=name,
                description=description or f"Complete the task: {name}",
                context={"id": "user_specified"},
                **selection,
            )
        if continuous or project_id:
            return await run_mode.start_continuous(
                specified_task_name=None if project_id else name,
                task_description=None if project_id else description,
                project_id=project_id,
                **selection,
                **({"single_selection": True} if not continuous else {}),
            )
        return await run_mode.start(
            name=name, description=description, context=context, **selection
        )

    except Exception as exc:
        owner._continuous_mode = False
        log_error(
            exc,
            context={
                "component": "core",
                "method": "start_run_mode",
                "task_name": name,
                "description": description,
            },
        )
        owner.current_runmode_status_summary = f"Error starting RunMode: {exc!s}"

        if owner._ui_update_callback:
            try:
                await owner._ui_update_callback()
            except Exception as callback_err:
                logger.error(f"Error in UI update callback: {callback_err}")

        raise

    finally:
        _RUNMODE_RUN.reset(run_token)
        owner._runmode_run_id = None
        owner._runmode_active = False
        owner._runmode_stream_callback = None
        owner.run_mode = None
        owner._ui_update_callback = None
        owner._temp_ws_callback = None

        if run_mode is None:
            owner._continuous_mode = False
        elif hasattr(run_mode, "continuous_mode") and not run_mode.continuous_mode:
            owner._continuous_mode = False

        logger.info(
            f"Exiting start_run_mode. Core _continuous_mode: {owner._continuous_mode}"
        )
