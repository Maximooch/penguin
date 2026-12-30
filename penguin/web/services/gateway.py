"""Compose gateway services with the existing FastAPI and PenguinCore lifetimes."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.middleware.trustedhost import TrustedHostMiddleware

from penguin.config import get_project_config_paths, load_config
from penguin.core_runtime.process_lifecycle import busy_session_ids
from penguin.gateway.channels import InboundContext, MCPAdapter
from penguin.gateway.dispatch import Dispatcher
from penguin.gateway.jobs import JobStore
from penguin.gateway.scheduler import SchedulerService
from penguin.gateway.settings import ConfigFile, GatewaySettings, RuntimeWatcher
from penguin.skills.registration import register_installed
from penguin.system.message_bus import MessageBus
from penguin.web.services.gateway_activity import Activity, overview

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI

__all__ = ["Gateway", "install_gateway", "register_gateway_routes"]

logger = logging.getLogger(__name__)


class Gateway:
    """One running worker, shared by web, CLI, webhook, MCP and timer clients."""

    def __init__(self, core: Any, config_root: Path, settings: GatewaySettings) -> None:
        self.core = core
        # Configuration follows Git roots, but tools can be limited to a
        # subdirectory. Keep execution and job ownership at the tool root.
        bootstrap = core.conversation_manager.bootstrap
        project = bootstrap.project
        self.config = ConfigFile(config_root)
        self.watcher = RuntimeWatcher(config_root, bootstrap)
        self.activity = Activity(core)
        self.dispatcher = Dispatcher(core, project, MessageBus.get_instance())
        database = Path(core.project_manager.storage.db_path)
        self.scheduler = SchedulerService(
            JobStore(database, project),
            self.dispatcher,
            concurrency=settings.concurrency,
        )
        self.mcp: Any = None
        self.settings = settings
        self.packages: list[str] = []

    def mount_mcp(self, app: FastAPI) -> None:
        """Expose Penguin's existing allowlisted tools through authenticated MCP."""
        from penguin.integrations.mcp.server import (
            MCPServerUnavailableError,
            build_penguin_mcp_server,
        )

        wrapper = build_penguin_mcp_server(self.core.tool_manager, core=self.core)
        try:
            server = wrapper.create_fastmcp()
        except MCPServerUnavailableError:
            logger.warning(
                "MCP disabled. Install the mcp extra and restart the daemon."
            )
            return
        if not hasattr(server, "streamable_http_app"):
            logger.warning("MCP disabled. Update the mcp extra for streamable HTTP.")
            return
        self.mcp = server
        self.mcp.settings.streamable_http_path = "/"
        self.mcp.settings.stateless_http = True
        self.mcp.settings.json_response = True
        self.dispatcher.register("mcp", MCPAdapter())

        @self.mcp.tool(name="penguin_chat")
        async def chat(
            text: str, agent_id: str = "default", session_id: str | None = None
        ) -> dict[str, Any]:
            """Ask Penguin. Reuse the returned session_id to continue the thread."""
            result = await self.dispatcher.request(
                "mcp",
                InboundContext(text=text, agent_id=agent_id, session_id=session_id),
            )
            return result.model_dump()

        app.mount("/mcp", self.mcp.streamable_http_app())

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        """Start in dependency order and always unwind partially started resources."""
        async with AsyncExitStack() as stack:
            resources = stack.enter_context(ExitStack())
            skills = self.core.conversation_manager.skill_manager
            if skills is not None:
                self.packages = register_installed(
                    self.core.tool_manager, skills, resources
                )
            self.activity.start()
            stack.callback(self.activity.stop)
            self.watcher.start()
            stack.callback(self.watcher.stop)
            await self.dispatcher.start()
            stack.push_async_callback(self.dispatcher.stop)
            if self.mcp is not None:
                await stack.enter_async_context(self.mcp.session_manager.run())
            await self.scheduler.start()
            stack.push_async_callback(self.scheduler.stop)
            yield

    def can_reload(self) -> bool:
        """Drain active turns before allowing the supervisor to replace the worker."""
        # Pause new claims while reserved work finishes so a busy heartbeat
        # cannot prevent a config change from ever taking effect.
        self.scheduler.paused = self.watcher.ready()
        return self.scheduler.paused and not (
            self.dispatcher.active or self.scheduler.busy or busy_session_ids(self.core)
        )

    async def snapshot(self) -> dict[str, Any]:
        """Read the current control surface, keeping disk reads off the event loop."""
        result = await asyncio.to_thread(
            overview,
            self.core,
            self.dispatcher.active.copy(),
            self.activity.last.copy(),
            busy_session_ids(self.core),
        )
        result.update(
            project=str(self.dispatcher.project),
            config_path=str(self.config.path),
            channels=list(self.dispatcher.channels),
            jobs=await asyncio.to_thread(self.scheduler.store.entries),
            events=list(self.activity.recent),
            packages=self.packages,
            model_ready=self.core.api_client is not None,
            mcp_requested=self.settings.mcp,
        )
        return result


def register_gateway_routes(app: FastAPI) -> None:
    """Install the host filter and local control routes before ASGI starts."""
    from penguin.web.gateway_routes import router

    if not app.state.auth_config.auth_enabled:
        raise RuntimeError("Penguin daemon requires authentication")
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"]
    )
    app.include_router(router)


def install_gateway(app: FastAPI, core: Any) -> Gateway:
    """Build the gateway once the shared core exists and before readiness."""
    project = get_project_config_paths()["project_root"]
    settings = GatewaySettings.model_validate(load_config().get("gateway", {}))
    gateway = Gateway(core, project, settings)
    app.state.gateway = gateway
    if settings.mcp:
        gateway.mount_mcp(app)
    return gateway
