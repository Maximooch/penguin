"""Penguin Web Application - FastAPI-based web interface and API.

This module provides the main web application components including the FastAPI app
factory and a programmatic API class for embedding Penguin in other applications.
"""

import logging
import os
from pathlib import Path
import asyncio
import time
import threading
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncGenerator, Callable, Dict, Optional

from penguin import __version__
from penguin.config import config, Config, _ensure_env_loaded
from penguin.core import PenguinCore
from penguin.core_runtime import startup as core_startup
from penguin.core_runtime.stream_cleanup import stop_producer
from penguin.run_mode import RunMode
from penguin.project.models import TaskStatus
from penguin.runtime.task_scope import TaskScopeError
from penguin.utils.callbacks import adapt_stream_callback
from penguin.utils.errors import PenguinError
from penguin.web.services import embedding
from penguin.llm.api_client import APIClient, ConnectionPoolManager
from penguin.llm.model_config import ModelConfig
from penguin.system.runtime_event_ledger import get_runtime_event_ledger
from penguin.system_prompt import SYSTEM_PROMPT
from penguin.tools import ToolManager
from penguin.utils.log_error import log_error
from penguin.web.services.startup import CoreStartup, StartupMiddleware
from penguin.web.services.system_status import start_vcs_watcher, stop_vcs_watcher
from penguin.web.services.file_search import get_file_search_service
from penguin.web.services.provider_credentials import (
    apply_credentials_to_environment,
    apply_credentials_to_runtime,
    get_provider_credentials,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

logger = logging.getLogger(__name__)

__all__ = ["PenguinAPI", "create_app", "get_or_create_core"]

# Global core instance for reuse
_core_instance: Optional[PenguinCore] = None
_core_lock = threading.Lock()
NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, max-age=0",
    "Pragma": "no-cache",
}

DEFAULT_DEV_CORS_ORIGINS = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://127.0.0.1:9000",
    "http://localhost:9000",
]

PROFILED_STARTUP_PATHS = {
    "/api/v1/agents",
    "/config",
    "/config/providers",
    "/provider",
    "/provider/auth",
    "/session",
}


def _web_profile_enabled() -> bool:
    """Return whether opt-in web endpoint timing logs are enabled."""
    value = os.getenv("PENGUIN_WEB_PROFILE", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def get_or_create_core() -> PenguinCore:
    """Get the global core instance or create it if it doesn't exist."""
    global _core_instance

    with _core_lock:
        if _core_instance is None:
            # Open the event ledger first, so events emitted while the core starts
            # continue each stream's stored sequence instead of reusing old ids.
            get_runtime_event_ledger()
            _core_instance = _create_core()

        return _core_instance


def _create_core() -> PenguinCore:
    """Create a new PenguinCore instance with proper configuration."""
    try:
        # Ensure .env files and persisted provider credentials are loaded before
        # Config/model resolution so API keys are available to ModelConfig.
        _ensure_env_loaded()
        _prime_provider_credentials_environment()

        # Create a proper Config object
        config_obj = Config.load_config()
        model_config = config_obj.model_config

        # A workspace-only onboarding is valid. Defer provider construction until
        # a model/provider has actually been configured.
        api_client = core_startup.build_api_client(
            model_config,
            system_prompt=SYSTEM_PROMPT,
            api_client_factory=APIClient,
            ensure_env_loaded=_ensure_env_loaded,
        )
        # Pass a stable dict derived from live Config
        config_dict = config_obj.to_dict() if hasattr(config_obj, "to_dict") else {}
        tool_manager = ToolManager(config_dict, log_error)

        # Create core with proper Config object
        core = PenguinCore(
            config=config_obj,
            api_client=api_client,
            tool_manager=tool_manager,
            model_config=model_config,
        )

        logger.info("PenguinCore initialized successfully for web interface")
        return core

    except Exception as e:
        logger.error("Failed to initialize PenguinCore (%s)", type(e).__name__)
        raise


def _prime_provider_credentials_environment() -> None:
    """Load persisted provider credentials into env before core creation."""
    try:
        records = get_provider_credentials()
    except Exception:
        logger.debug("Failed to read persisted provider credentials", exc_info=True)
        return

    if not isinstance(records, dict) or not records:
        return

    for provider_id, record in records.items():
        if not isinstance(provider_id, str) or not isinstance(record, dict):
            continue
        try:
            apply_credentials_to_environment(provider_id, record)
        except Exception:
            logger.debug(
                "Failed to prime persisted provider credentials for %s",
                provider_id,
                exc_info=True,
            )


def _rehydrate_provider_credentials(core: PenguinCore) -> None:
    """Apply persisted provider credentials to runtime environment."""
    try:
        records = get_provider_credentials()
    except Exception:
        logger.debug("Failed to read persisted provider credentials", exc_info=True)
        return

    if not isinstance(records, dict) or not records:
        return

    for provider_id, record in records.items():
        if not isinstance(provider_id, str) or not isinstance(record, dict):
            continue
        try:
            apply_credentials_to_runtime(core, provider_id, record)
        except Exception:
            logger.debug(
                "Failed to apply persisted provider credentials for %s",
                provider_id,
                exc_info=True,
            )


def create_app() -> "FastAPI":
    """Create and configure the FastAPI application."""
    # AuthenticationMiddleware reads its key material during construction.
    # Load the persistent user environment before importing and instantiating
    # AuthConfig so a normal `penguin-web` restart retains dedicated service
    # credentials such as LINK_API_KEY.
    _ensure_env_loaded()

    try:
        from fastapi import FastAPI, Request, Response
        from fastapi.responses import FileResponse, JSONResponse
        from starlette.middleware.base import RequestResponseEndpoint
        from fastapi.staticfiles import StaticFiles
        from fastapi.middleware.cors import CORSMiddleware
        from .routes import router, get_capabilities
        from .run_routes import run_router
        from .integrations.github_webhook import router as github_webhook_router
        from .middleware.auth import AuthenticationMiddleware, AuthConfig
        from .middleware.upload_limit import UploadBodyLimitMiddleware
        from .schemas.operations import HTML_PAGE
        from .sse_events import router as sse_router, set_core_instance
    except ImportError:
        raise ImportError(
            "FastAPI and related dependencies not available. "
            "Install with: pip install penguin-ai[web]"
        )

    async def initialize() -> None:
        core = await asyncio.to_thread(get_or_create_core)
        app.state.core = core
        await asyncio.to_thread(_rehydrate_provider_credentials, core)
        try:
            logger.info(
                "Model configs loaded: %s",
                list((getattr(core.config, "model_configs", {}) or {}).keys()),
            )
        except Exception:
            logger.info("Model configs loaded: unknown")
        router.core = core

        # Set core for SSE router
        set_core_instance(core)

        if not getattr(app.state, "integrations_registered", False):
            register_integrations(core)
            app.state.integrations_registered = True
            app.openapi_schema = None
        if not app.state.managed_lifespan:
            return
        file_search = get_file_search_service()
        try:
            await file_search.start()
            runtime_config = getattr(core, "runtime_config", None)
            search_root = (
                getattr(runtime_config, "active_root", None)
                or getattr(runtime_config, "project_root", None)
                or getattr(runtime_config, "workspace_root", None)
            )
            if isinstance(search_root, str) and search_root:
                file_search.prewarm(search_root)
        except Exception:
            logger.debug("Unable to start file-search index", exc_info=True)
        try:
            start_vcs_watcher(core)
        except Exception:
            logger.debug("Unable to start VCS watcher", exc_info=True)
        from penguin.web.services.github_worker import start_github_worker
        from penguin.web.services.run_recovery import start_run_recovery

        await start_run_recovery(app, core)
        await start_github_worker(app, core)
        # Pre-warm TLS keep-alive connection to Link inference broker in background
        # so the first inference request skips TCP + TLS handshake (~100ms).
        prewarm_url = (
            os.getenv("LINK_INFERENCE_BASE_URL")
            or os.getenv("LINK_INFERENCE_URL")
            or os.getenv("LINK_PREWARM_ORIGIN")
            or ""
        ).strip()
        if prewarm_url:

            async def _prewarm_tls(url: str) -> None:
                try:
                    client = await ConnectionPoolManager.get_instance().get_client(url)
                    await client.head(url, timeout=5.0)
                except Exception:
                    logger.debug("Link TLS prewarm failed", exc_info=True)

            app.state.prewarm = asyncio.create_task(_prewarm_tls(prewarm_url))

        # Register permission and question listeners before any request, so a
        # prompt raised by a webhook or WebSocket task still reaches clients.
        from .routes import (
            _setup_approval_websocket_callbacks,
            _setup_question_event_callbacks,
        )

        _setup_approval_websocket_callbacks()
        _setup_question_event_callbacks()

    def register_integrations(core: PenguinCore) -> None:
        # Only import a2a-sdk + sqlalchemy when A2A is explicitly configured.
        if (
            os.getenv("PENGUIN_A2A_API_KEY", "").strip()
            and os.getenv("PENGUIN_A2A_BASE_URL", "").strip()
        ):
            from penguin.web.services.a2a import add_penguin_a2a_routes

            add_penguin_a2a_routes(app, core)

        # Optionally include MCP HTTP router when enabled
        try:
            mcp_conf: Dict[str, Any] = (
                config.get("mcp", {}) if isinstance(config, dict) else {}
            )
            srv_conf: Dict[str, Any] = (
                mcp_conf.get("server", {}) if isinstance(mcp_conf, dict) else {}
            )
            http_conf: Dict[str, Any] = (
                srv_conf.get("http", {}) if isinstance(srv_conf, dict) else {}
            )
            if bool(http_conf.get("enabled", False)):
                from penguin.integrations.mcp.server import MCPServer
                from penguin.integrations.mcp.http_server import (
                    get_router as get_mcp_router,
                )

                allow_patterns = srv_conf.get("allow_tools") or ["*"]
                deny_patterns = srv_conf.get("deny_tools") or [
                    "browser_*",
                    "pydoll_*",
                    "reindex_workspace",
                ]
                mcp_server = MCPServer(
                    core.tool_manager,
                    allow=allow_patterns,
                    deny=deny_patterns,
                    confirm_required_write=True,
                )
                oauth2_conf = (
                    http_conf.get("oauth2")
                    if isinstance(http_conf.get("oauth2"), dict)
                    else None
                )
                app.include_router(get_mcp_router(mcp_server, oauth2=oauth2_conf))
        except Exception:
            logger.warning("MCP HTTP router unavailable", exc_info=True)

    async def shutdown(core: PenguinCore) -> None:
        from penguin.web.services.chat_requests import stop_chat_requests
        from penguin.web.services.github_worker import stop_github_worker
        from penguin.web.services.run_recovery import stop_run_recovery

        await stop_github_worker(app)
        await stop_run_recovery(app)
        await stop_chat_requests()
        prewarm = getattr(app.state, "prewarm", None)
        if prewarm is not None:
            prewarm.cancel()
            await asyncio.gather(prewarm, return_exceptions=True)
        file_search = get_file_search_service()
        process_tools = getattr(
            getattr(core, "tool_manager", None), "_process_tools", None
        )
        if process_tools is not None:
            await asyncio.to_thread(process_tools.cleanup)
        from penguin.web.services.oauth_listener import close_callback_listener

        await close_callback_listener()
        # Shutdown: close connection pools
        logger.info("Penguin web application shutting down...")
        try:
            await file_search.stop()
        except Exception:
            logger.debug("Unable to stop file-search index", exc_info=True)
        try:
            await stop_vcs_watcher()
        except Exception:
            logger.debug("Unable to stop VCS watcher", exc_info=True)
        try:
            from penguin.orchestration.dynamic.service import close_workflows

            await close_workflows(core)
        except Exception:
            logger.warning("Unable to drain dynamic workflows", exc_info=True)
        try:
            shutdown_agents = getattr(
                getattr(core, "tool_manager", None),
                "shutdown_background_agents",
                None,
            )
            if callable(shutdown_agents):
                await shutdown_agents()
        except Exception:
            logger.warning("Unable to stop background agents", exc_info=True)
        manager = getattr(core, "tool_manager", None)
        mcp_service = getattr(manager, "mcp_service", None)
        if mcp_service is not None:
            await mcp_service.shutdown()
        stop_memory = getattr(manager, "close_memory_provider", None) or getattr(
            manager, "stop_memory_indexing", None
        )
        if callable(stop_memory):
            await stop_memory()
        from penguin.core_runtime.session_lookup import close_session_stores

        await asyncio.to_thread(close_session_stores, core)
        # Last, so events emitted while shutting down are kept for replay.
        from .sse_events import flush_runtime_event_ledger

        await flush_runtime_event_ledger(core)
        try:
            pool = ConnectionPoolManager.get_instance()
            await pool.close_all()
            logger.info("Connection pools closed successfully")
        except Exception as e:
            logger.warning(f"Error closing connection pools: {e}")

    startup = CoreStartup(initialize)

    @asynccontextmanager
    async def lifespan(app: "FastAPI") -> AsyncGenerator[None, None]:
        logger.info("Penguin web application starting up")
        app.state.managed_lifespan = True
        startup.start()
        try:
            yield
        finally:
            try:
                await startup.stop()
                if app.state.core is not None:
                    await shutdown(app.state.core)
            finally:
                app.state.managed_lifespan = False
                await auth_config.limits.close()

    hosted_mode = (
        os.environ.get("PENGUIN_TOOL_ENVIRONMENT", "").strip().lower() == "hosted"
    )
    app = FastAPI(
        lifespan=lifespan,
        title="Penguin",
        description="AI Assistant with reasoning, memory, and tool use capabilities",
        version=__version__,
        openapi_url=None if hosted_mode else "/openapi.json",
        docs_url=None if hosted_mode else "/api/docs",
        redoc_url=None if hosted_mode else "/api/redoc",
    )

    app.state.managed_lifespan = False
    app.state.core = None
    app.state.startup = startup
    app.add_middleware(StartupMiddleware, startup=startup)

    if _web_profile_enabled():

        @app.middleware("http")
        async def profile_startup_endpoint(
            request: Request, call_next: RequestResponseEndpoint
        ) -> Response:
            """Log timing for TUI startup endpoints when profiling is enabled."""
            start = time.perf_counter()
            status_code = 500
            try:
                response = await call_next(request)
                status_code = response.status_code
                return response
            finally:
                path = request.url.path
                if path in PROFILED_STARTUP_PATHS:
                    duration_ms = (time.perf_counter() - start) * 1000
                    logging.getLogger("uvicorn.error").info(
                        "web.profile endpoint=%s method=%s status=%s duration_ms=%.2f",
                        path,
                        request.method,
                        status_code,
                        duration_ms,
                    )

    app.add_middleware(UploadBodyLimitMiddleware)

    auth_config = AuthConfig()
    app.state.auth_config = auth_config
    app.add_middleware(AuthenticationMiddleware, config=auth_config)

    # The outer CORS middleware handles browser preflights before authentication
    # and exposes retry hints only to origins on the allowlist.
    origins_env = os.getenv("PENGUIN_CORS_ORIGINS", "").strip()
    origins_list = [
        o.strip() for o in origins_env.split(",") if o.strip()
    ] or DEFAULT_DEV_CORS_ORIGINS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Retry-After"],
    )

    # Include API routes
    from penguin.web.browser_routes import browser_router
    from penguin.web.dynamic_routes import dynamic_router
    from penguin.web.environment_routes import environment_router
    from penguin.web.mcp_routes import mcp_router
    from penguin.web.prompt_routes import prompt_router

    app.include_router(dynamic_router)
    app.include_router(browser_router)
    app.include_router(environment_router)
    app.include_router(mcp_router)
    app.include_router(prompt_router)
    app.include_router(router)
    app.include_router(sse_router)
    app.include_router(run_router)
    app.include_router(github_webhook_router)

    # Mount static files for web UI
    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

        @app.get("/", responses=HTML_PAGE)
        async def read_root() -> Response:
            """Serve the main web UI."""
            index_path = static_dir / "index.html"
            if index_path.exists():
                return FileResponse(str(index_path), headers=NO_CACHE_HEADERS)
            return JSONResponse({"message": "Penguin API is running. Web UI not found."})

        @app.get("/chat", responses=HTML_PAGE)
        async def read_chat() -> Response:
            """Serve the legacy chat UI at a stable explicit path."""
            index_path = static_dir / "index.html"
            if index_path.exists():
                return FileResponse(str(index_path), headers=NO_CACHE_HEADERS)
            return JSONResponse({"message": "Penguin chat UI not found."})

        @app.get("/dashboard", responses=HTML_PAGE)
        async def read_dashboard() -> Response:
            """Serve the dashboard UI."""
            dashboard_path = static_dir / "dashboard.html"
            if dashboard_path.exists():
                return FileResponse(str(dashboard_path), headers=NO_CACHE_HEADERS)
            return JSONResponse({"message": "Dashboard not found."})

        @app.get("/authorize", responses=HTML_PAGE)
        async def read_authorize() -> Response:
            """Serve the lightweight local authorization UI."""
            authorize_path = static_dir / "authorize.html"
            if authorize_path.exists():
                return FileResponse(str(authorize_path), headers=NO_CACHE_HEADERS)
            return JSONResponse({"message": "Authorization UI not found."})

    else:

        @app.get("/")
        async def api_root() -> dict[str, Any]:
            """API root endpoint with service information."""
            core = app.state.core or await asyncio.to_thread(get_or_create_core)
            capabilities = await get_capabilities(core)
            return {
                "name": "Penguin API",
                "version": __version__,
                "status": "running",
                "description": "AI Assistant with reasoning, memory, and tool use capabilities",
                "endpoints": {
                    "docs": "/api/docs",
                    "redoc": "/api/redoc",
                    "chat": "/api/v1/chat/message",
                    "conversations": "/api/v1/conversations",
                    "health": "/api/v1/health",
                },
                "features": [
                    "Multi-turn conversations",
                    "Memory and context management",
                    "Tool and action execution",
                    "Project and task management",
                    "WebSocket streaming",
                ],
                "capabilities": capabilities,
            }

    return app


class PenguinAPI:
    """In-process, asynchronous chat and project API.

    The caller owns an injected core. With no argument the API borrows the
    process-wide web core. Neither path starts an HTTP server or closes the core.
    """

    def __init__(self, core: PenguinCore | None = None) -> None:
        self.core = get_or_create_core() if core is None else core

    async def chat(
        self,
        message: str,
        conversation_id: str | None = None,
        image_path: str | None = None,
        tools_enabled: bool = True,
        streaming: bool = False,
        max_iterations: int | None = None,
        on_chunk: Callable[..., Any] | None = None,
        include_reasoning: bool = False,
    ) -> dict[str, Any]:
        """Process a chat turn and return a result with status and assistant text.

        Named conversations must already exist. Disabling tools uses a single
        turn without action execution or provider tool schemas. The optional
        callback can accept (chunk) or (chunk, message_type).
        """
        if getattr(self.core, "engine", None) is None:
            return {
                **embedding.failure("Engine not available."),
                "assistant_response": "",
            }
        input_data = {"text": message}
        if image_path:
            input_data["image_path"] = image_path
        effective_streaming = streaming or include_reasoning or on_chunk is not None
        reasoning: list[str] = []
        callback = adapt_stream_callback(on_chunk, suppress_errors=False)

        async def forward(chunk: str, message_type: str = "assistant") -> None:
            if include_reasoning and message_type == "reasoning" and chunk:
                reasoning.append(chunk)
            if callback:
                try:
                    await callback(chunk, message_type)
                except Exception as exc:
                    # Never repeat a callback whose implementation raised TypeError.
                    logger.warning("Chat callback failed (%s)", type(exc).__name__)

        try:
            with embedding.chat_scope(conversation_id) as selected:
                raw = await self.core.process(
                    input_data=input_data,
                    conversation_id=selected,
                    streaming=effective_streaming,
                    max_iterations=max_iterations,
                    stream_callback=forward if effective_streaming else None,
                    **(
                        {"multi_step": False, "context": {"tools_enabled": False}}
                        if not tools_enabled
                        else {}
                    ),
                )
            result = embedding.chat_result(raw)
            if include_reasoning and not result.get("error"):
                result["reasoning"] = "".join(reasoning)
            return result
        except TaskScopeError:
            return {
                **embedding.failure("Invalid or conflicting conversation ID."),
                "assistant_response": "",
            }
        except Exception as exc:
            logger.error("PenguinAPI chat failed (%s)", type(exc).__name__)
            return {**embedding.failure("Chat failed."), "assistant_response": ""}

    async def stream_chat(
        self,
        message: str,
        conversation_id: str | None = None,
        image_path: str | None = None,
        max_iterations: int | None = None,
        *,
        tools_enabled: bool = True,
    ) -> AsyncGenerator[tuple[str, str], None]:
        """Yield (message_type, text) and raise PenguinError on terminal failure."""
        queue: asyncio.Queue[tuple[str, str] | dict[str, Any]] = asyncio.Queue(32)
        closing = False

        async def on_chunk(chunk: str, message_type: str = "assistant") -> None:
            if not closing:
                await queue.put((message_type, chunk))

        async def run() -> None:
            try:
                result = await self.chat(
                    message,
                    conversation_id=conversation_id,
                    image_path=image_path,
                    streaming=True,
                    tools_enabled=tools_enabled,
                    max_iterations=max_iterations,
                    on_chunk=on_chunk,
                )
                if not closing:
                    await queue.put(result)
            except asyncio.CancelledError:
                if not closing:
                    await queue.put(embedding.failure("Chat cancelled."))
                raise
            except Exception as exc:
                logger.error("Chat stream failed (%s)", type(exc).__name__)
                if not closing:
                    await queue.put(embedding.failure("Chat stream failed."))

        task = asyncio.create_task(run())
        received_text = False
        try:
            while True:
                event = await queue.get()
                if isinstance(event, dict):
                    if event.get("error"):
                        raise PenguinError(
                            event["message"], code="CHAT_FAILED", recoverable=False
                        )
                    if not received_text and event.get("assistant_response"):
                        yield "assistant", event["assistant_response"]
                    break
                kind, text = event
                received_text |= kind == "assistant" and bool(text)
                yield kind, text
        finally:
            closing = True
            await stop_producer(task)

    async def create_conversation(self, name: str | None = None) -> str:
        """Create a persisted conversation and return its ID for subsequent calls."""
        from penguin.web.services.session_view import create_session_info

        info = await asyncio.to_thread(create_session_info, self.core, title=name)
        return info["id"]

    async def list_conversations(
        self, *, limit: int = 100, offset: int = 0, search_term: str | None = None
    ) -> list[dict[str, Any]]:
        """List conversation summaries using the synchronous core facade."""
        return await asyncio.to_thread(
            self.core.list_conversations,
            limit=limit,
            offset=offset,
            search_term=search_term,
        )

    async def get_conversation_history(
        self, conversation_id: str, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Read visible messages without activating or silently creating a session."""
        from penguin.system.conversation_manager import ConversationManager
        from penguin.web.services.session_admission import (
            SessionAdmissionError,
            read_existing_session,
        )

        try:
            session = await asyncio.to_thread(
                read_existing_session,
                self.core,
                conversation_id,
                agent_id=getattr(
                    self.core.conversation_manager, "current_agent_id", None
                ),
            )
        except SessionAdmissionError as exc:
            if exc.status_code == 404:
                raise KeyError("Conversation not found.") from None
            if exc.status_code == 422:
                raise ValueError("Invalid conversation ID.") from None
            raise PenguinError(
                "Could not read conversation.", code="CONVERSATION_READ_FAILED"
            ) from None
        return ConversationManager.history_for_session(
            session, include_system=False, limit=limit
        )

    async def get_project(
        self, project_id: str, *, include_tasks: bool = False
    ) -> dict[str, Any] | None:
        """Inspect a project by ID, or return None when absent."""
        return await embedding.get_project(
            self.core, project_id, include_tasks=include_tasks
        )

    async def list_projects(
        self, *, status: str | None = None
    ) -> list[dict[str, Any]]:
        """Inspect project summaries, optionally filtering by project status."""
        return await embedding.list_projects(self.core, status=status)

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Return a detached task snapshot, or None when absent."""
        return await embedding.get_task(self.core, task_id)

    async def list_tasks(
        self,
        *,
        project_id: str | None = None,
        status: TaskStatus | str | None = None,
        parent_task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Inspect tasks, preserving project status and phase as distinct fields."""
        return await embedding.list_tasks(
            self.core, project_id=project_id, status=status, parent_task_id=parent_task_id
        )

    async def run_task(
        self,
        task_description: str = "",
        max_iterations: int | None = None,
        project_id: str | None = None,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
        directory: str | None = None,
    ) -> dict[str, Any]:
        """Run one existing project task by ID or unambiguous title through RunMode.

        The positional task_description is the historical title selector.
        Only the review workflow can approve a completed execution.
        """
        try:
            return await embedding.run_project_task(
                self.core,
                RunMode(core=self.core, max_iterations=max_iterations),
                title=task_description,
                task_id=task_id,
                project_id=project_id,
                session_id=session_id,
                directory=directory,
            )
        except Exception as exc:
            logger.error("PenguinAPI task failed (%s)", type(exc).__name__)
            return embedding.failure(
                "Task execution failed.", task_id=task_id, project_id=project_id
            )

    async def resume_with_clarification(
        self,
        task_id: str,
        answer: str,
        answered_by: str | None = None,
        *,
        question_id: str | None = None,
        session_id: str | None = None,
        directory: str | None = None,
    ) -> dict[str, Any]:
        """Answer one open question in the original task's execution scope."""
        try:
            return await embedding.run_project_task(
                self.core,
                RunMode(core=self.core),
                resume=True,
                task_id=task_id,
                answer=answer,
                answered_by=answered_by,
                question_id=question_id,
                session_id=session_id,
                directory=directory,
            )
        except Exception as exc:
            logger.error("PenguinAPI resume failed (%s)", type(exc).__name__)
            return embedding.failure("Task resume failed.", task_id=task_id)

    def get_health(self) -> dict[str, Any]:
        """Report component readiness without contacting a model provider."""
        readiness = {
            "core_initialized": self.core is not None,
            **{
                f"{name}_ready": getattr(self.core, name, None) is not None
                for name in ("engine", "api_client", "tool_manager", "conversation_manager")
            },
        }
        ready = all(readiness.values())
        return {
            "status": "healthy" if ready else "unhealthy",
            "ready": ready,
            **readiness,
        }
