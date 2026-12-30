"""Serve one foreground Penguin application for an OS supervisor."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from penguin.daemon.state import Gateway, Layout, claim, workspace_environment

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["HEALTH_PATH", "INSTANCE_HEADER", "GatewayController", "run"]

logger = logging.getLogger(__name__)

HEALTH_PATH = "/api/v1/health"
INSTANCE_HEADER = "x-penguin-daemon-instance"


class _GatewayIdentity:
    """Identify the bound process on health responses, even during startup."""

    def __init__(self, app: ASGIApp, instance_id: str) -> None:
        self.app = app
        self.header = (INSTANCE_HEADER.encode("ascii"), instance_id.encode("ascii"))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != HEALTH_PATH:
            await self.app(scope, receive, send)
            return

        async def identify(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append(self.header)
            await send(message)

        await self.app(scope, receive, identify)


class GatewayController:
    """Tie workspace ownership to the original app's startup and shutdown."""

    def __init__(self, layout: Layout, owner: Gateway) -> None:
        self.layout = layout
        self.owner = owner
        self.failed = False
        self.supervisor: Any | None = None
        self.supervisor_task: asyncio.Task[None] | None = None
        self.scheduler_task: asyncio.Task[None] | None = None

    async def _watch(self, app: Any, server: Any) -> None:
        try:
            while not server.should_exit:
                if app.state.startup.phase == "failed":
                    self.failed = True
                    server.should_exit = True
                    return
                if await asyncio.to_thread(
                    self.layout.stop_requested, self.owner.instance_id
                ):
                    server.should_exit = True
                    return
                core = getattr(app.state, "core", None)
                if app.state.startup.phase == "ready" and core is not None:
                    if self.supervisor_task is None:
                        from penguin.core_runtime.goal_continuation import (
                            GoalSupervisor,
                        )

                        self.supervisor = GoalSupervisor(core, self.layout)
                        self.supervisor_task = asyncio.create_task(
                            self.supervisor.run(), name="penguin-goal-supervisor"
                        )
                    elif self.supervisor_task.done():
                        raise RuntimeError("Goal supervisor stopped unexpectedly")
                    if self.scheduler_task is None:
                        from penguin.daemon.schedules import run_schedules

                        self.scheduler_task = asyncio.create_task(
                            run_schedules(core, self.layout), name="penguin-scheduler"
                        )
                    elif self.scheduler_task.done():
                        raise RuntimeError("Scheduler stopped unexpectedly")
                await asyncio.sleep(0.25)
        except Exception:
            # Losing the control channel must not leave an unmanageable runtime.
            self.failed = True
            server.should_exit = True
            logger.exception("Daemon control loop failed")
        finally:
            if self.supervisor is not None:
                self.supervisor.begin_shutdown()
            if self.scheduler_task is not None:
                self.scheduler_task.cancel()

    def configure(self, app: Any, server: Any) -> None:
        """Install the control task inside the application's existing lifespan."""
        app.add_middleware(_GatewayIdentity, instance_id=self.owner.instance_id)
        prior = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app: Any) -> AsyncIterator[Any]:
            async with prior(app) as state:
                watcher = asyncio.create_task(
                    self._watch(app, server), name="penguin-daemon-control"
                )
                try:
                    yield state
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                    if self.scheduler_task is not None:
                        await asyncio.gather(
                            self.scheduler_task, return_exceptions=True
                        )
                    if self.supervisor_task is not None:
                        self.supervisor_task.cancel()
                        await asyncio.gather(
                            self.supervisor_task, return_exceptions=True
                        )
                        await self.supervisor.stop()

        app.router.lifespan_context = lifespan


def run(layout: Layout, host: str, port: int) -> int:
    """Run in the foreground, publishing one local API with no reload worker."""
    layout.workspace.mkdir(parents=True, exist_ok=True)
    settings = dict(
        HOST=host,
        PORT=str(port),
        DEBUG="false",
        PENGUIN_WEB_LOG_ENABLED="true",
        PENGUIN_WEB_LOG_FILE=str(layout.log),
    )
    prior_directory = os.getcwd()
    os.chdir(layout.workspace)
    try:
        with (
            workspace_environment(layout, **settings),
            claim(layout, host, port) as owner,
        ):
            from penguin.web.server import start_server

            controller = GatewayController(layout, owner)
            start_server(
                host, port, debug=False, configure_gateway=controller.configure
            )
            return int(controller.failed)
    finally:
        os.chdir(prior_directory)
