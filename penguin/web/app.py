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
import typing
from contextlib import asynccontextmanager, suppress
from typing import Optional, Dict, Any, List, AsyncGenerator, Callable, Awaitable

from penguin import __version__
from penguin.config import config, Config, _ensure_env_loaded
from penguin.core import PenguinCore
from penguin.core_runtime import startup as core_startup
from penguin.run_mode import RunMode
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

if typing.TYPE_CHECKING:
    from fastapi import FastAPI

logger = logging.getLogger(__name__)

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


def create_app(*, gateway: bool = False) -> "FastAPI":
    """Create and configure the FastAPI application."""
    # AuthenticationMiddleware reads its key material during construction.
    # Load the persistent user environment before importing and instantiating
    # AuthConfig so a normal `penguin-web` restart retains dedicated service
    # credentials such as LINK_API_KEY.
    _ensure_env_loaded()

    try:
        from fastapi import FastAPI
        from fastapi.responses import FileResponse
        from fastapi.staticfiles import StaticFiles
        from fastapi.middleware.cors import CORSMiddleware
        from .routes import router, get_capabilities
        from .run_routes import run_router
        from .integrations.github_webhook import router as github_webhook_router
        from .middleware.auth import AuthenticationMiddleware, AuthConfig
        from .middleware.upload_limit import UploadBodyLimitMiddleware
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
        github_webhook_router.core = core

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
        from penguin.web.services.run_recovery import start_run_recovery

        await start_run_recovery(app, core)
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
        if gateway:
            from penguin.web.services.gateway import install_gateway

            # The workspace controller resumes claims once startup is ready.
            install_gateway(app, core).scheduler.paused = True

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
        from penguin.web.services.run_recovery import stop_run_recovery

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
            shutdown_agents = getattr(
                getattr(core, "tool_manager", None),
                "shutdown_background_agents",
                None,
            )
            if callable(shutdown_agents):
                await shutdown_agents()
        except Exception:
            logger.warning("Unable to stop background agents", exc_info=True)
        stop_indexing = getattr(
            getattr(core, "tool_manager", None), "stop_memory_indexing", None
        )
        if callable(stop_indexing):
            await stop_indexing()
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

    startup = CoreStartup(
        initialize, services=(lambda: app.state.gateway.lifespan()) if gateway else None
    )

    @asynccontextmanager
    async def lifespan(app: "FastAPI"):
        logger.info("Penguin web application starting up")
        app.state.managed_lifespan = True
        startup.start()
        try:
            yield
        finally:
            await startup.stop()
            if app.state.core is not None:
                await shutdown(app.state.core)
            app.state.managed_lifespan = False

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
        async def profile_startup_endpoint(request, call_next):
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

    # Configure CORS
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
    )

    # Add authentication middleware (applies after CORS)
    auth_config = AuthConfig(daemon=True) if gateway else AuthConfig()
    app.state.auth_config = auth_config
    app.add_middleware(AuthenticationMiddleware, config=auth_config)

    # Include API routes
    app.include_router(router)
    app.include_router(sse_router)
    app.include_router(run_router)
    app.include_router(github_webhook_router)
    if gateway:
        from penguin.web.services.gateway import register_gateway_routes

        register_gateway_routes(app)

    # Mount static files for web UI
    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

        @app.get("/")
        async def read_root():
            """Serve the main web UI."""
            index_path = static_dir / "index.html"
            if index_path.exists():
                return FileResponse(str(index_path), headers=NO_CACHE_HEADERS)
            return {"message": "Penguin API is running. Web UI not found."}

        @app.get("/chat")
        async def read_chat():
            """Serve the legacy chat UI at a stable explicit path."""
            index_path = static_dir / "index.html"
            if index_path.exists():
                return FileResponse(str(index_path), headers=NO_CACHE_HEADERS)
            return {"message": "Penguin chat UI not found."}

        @app.get("/dashboard")
        async def read_dashboard():
            """Serve the dashboard UI."""
            filename = "control.html" if gateway else "dashboard.html"
            dashboard_path = static_dir / filename
            if dashboard_path.exists():
                return FileResponse(str(dashboard_path), headers=NO_CACHE_HEADERS)
            return {"message": "Dashboard not found."}

        @app.get("/authorize")
        async def read_authorize():
            """Serve the lightweight local authorization UI."""
            authorize_path = static_dir / "authorize.html"
            if authorize_path.exists():
                return FileResponse(str(authorize_path), headers=NO_CACHE_HEADERS)
            return {"message": "Authorization UI not found."}

    else:

        @app.get("/")
        async def api_root():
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
    """Programmatic API interface for Penguin.

    This class provides a convenient way to interact with Penguin programmatically
    from other Python applications without going through the HTTP API.

    Example:
        ```python
        api = PenguinAPI()
        response = await api.chat("Hello, how can you help me?")
        print(response["assistant_response"])
        ```
    """

    def __init__(self, core: Optional[PenguinCore] = None):
        """Initialize the API interface.

        Args:
            core: Optional PenguinCore instance. If not provided, a global instance will be used.
        """
        self.core = core or get_or_create_core()
        logger.info("PenguinAPI interface initialized")

    async def chat(
        self,
        message: str,
        conversation_id: Optional[str] = None,
        image_path: Optional[str] = None,
        tools_enabled: bool = True,
        streaming: bool = False,
        max_iterations: Optional[int] = None,
        on_chunk: Optional[Callable[[str, str], Awaitable[None]]] = None,
        include_reasoning: bool = False,
    ) -> Dict[str, Any]:
        """Send a chat message and get a response.

        This method now uses the conversational `run_response` engine for a more
        natural multi-turn chat experience.

        Args:
            message: The message to send
            conversation_id: Optional conversation ID to continue an existing conversation
            image_path: Optional path to an image file for vision models
            tools_enabled: Whether to enable tool use (currently respected by Engine)
            streaming: Whether to use streaming for responses
            max_iterations: Optional explicit conversational turn limit.

        Returns:
            Dictionary containing the response and any action results
        """
        try:
            if not self.core.engine:
                return {
                    "error": "Engine not available",
                    "assistant_response": "The core Engine is not available for processing.",
                    "action_results": [],
                }

            input_data: Dict[str, Any] = {"text": message}
            if image_path:
                input_data["image_path"] = image_path

            effective_streaming = streaming or include_reasoning or on_chunk is not None
            reasoning_chunks: List[str] = []
            stream_callback: Optional[Callable[[str, str], Awaitable[None]]] = None

            if effective_streaming:

                async def _forward_chunk(
                    chunk: str, message_type: str = "assistant"
                ) -> None:
                    if include_reasoning and message_type == "reasoning" and chunk:
                        reasoning_chunks.append(chunk)
                    if on_chunk:
                        try:
                            if asyncio.iscoroutinefunction(on_chunk):
                                await on_chunk(chunk, message_type)
                            else:
                                await asyncio.to_thread(on_chunk, chunk, message_type)
                        except TypeError:
                            if asyncio.iscoroutinefunction(on_chunk):
                                await on_chunk(chunk)  # type: ignore[misc]
                            else:
                                await asyncio.to_thread(on_chunk, chunk)
                        except (
                            Exception
                        ) as cb_err:  # pragma: no cover - defensive logging
                            logger.warning(
                                "PenguinAPI chat on_chunk callback failed: %s", cb_err
                            )

                stream_callback = _forward_chunk

            process_result = await self.core.process(
                input_data=input_data,
                conversation_id=conversation_id,
                streaming=effective_streaming,
                max_iterations=max_iterations,
                stream_callback=stream_callback,
            )

            if include_reasoning:
                process_result["reasoning"] = "".join(reasoning_chunks)

            return process_result

        except Exception as e:
            logger.error(f"Error in chat API: {str(e)}")
            return {"error": str(e), "assistant_response": "", "action_results": []}

    async def stream_chat(
        self,
        message: str,
        conversation_id: Optional[str] = None,
        image_path: Optional[str] = None,
        max_iterations: Optional[int] = None,
    ) -> AsyncGenerator[tuple[str, str], None]:
        """Stream chat responses as (message_type, chunk) tuples."""

        queue: asyncio.Queue[tuple[Optional[str], Optional[str]]] = asyncio.Queue()

        async def _on_chunk(chunk: str, message_type: str = "assistant") -> None:
            await queue.put((message_type, chunk))

        async def _runner() -> None:
            try:
                await self.chat(
                    message,
                    conversation_id=conversation_id,
                    image_path=image_path,
                    streaming=True,
                    max_iterations=max_iterations,
                    on_chunk=_on_chunk,
                )
            finally:
                await queue.put((None, None))

        runner_task = asyncio.create_task(_runner())
        try:
            while True:
                message_type, chunk = await queue.get()
                if message_type is None:
                    break
                yield message_type, chunk or ""
        finally:
            runner_task.cancel()
            with suppress(asyncio.CancelledError):
                await runner_task

    async def create_conversation(self, name: Optional[str] = None) -> str:
        """Create a new conversation.

        Args:
            name: Optional name for the conversation

        Returns:
            The conversation ID
        """
        try:
            conversation_id = await self.core.conversation_manager.create_conversation(
                name
            )
            return conversation_id
        except Exception as e:
            logger.error(f"Error creating conversation: {str(e)}")
            raise

    async def list_conversations(self) -> List[Dict[str, Any]]:
        """List all conversations.

        Returns:
            List of conversation summaries
        """
        try:
            conversations = await self.core.conversation_manager.list_conversations()
            return conversations
        except Exception as e:
            logger.error(f"Error listing conversations: {str(e)}")
            raise

    async def get_conversation_history(
        self, conversation_id: str
    ) -> List[Dict[str, Any]]:
        """Get the message history for a conversation.

        Args:
            conversation_id: The conversation ID

        Returns:
            List of messages in the conversation
        """
        try:
            # Switch to the conversation
            await self.core.conversation_manager.switch_conversation(conversation_id)

            # History returned to a caller is human-facing; model formatting may
            # include private runtime prompts and remains internal.
            conversation = self.core.conversation_manager.conversation
            get_human_history = getattr(conversation, "get_human_history", None)
            if callable(get_human_history):
                return get_human_history()
            return conversation.get_history()
        except Exception as e:
            logger.error(f"Error getting conversation history: {str(e)}")
            raise

    async def run_task(
        self,
        task_description: str,
        max_iterations: Optional[int] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run a task through RunMode so programmatic callers get current lifecycle truth.

        This keeps the library surface aligned with the web route and backend runtime:
        clarification-needed and other non-terminal outcomes should survive instead of being flattened into engine-only semantics.
        """
        try:
            run_mode = RunMode(
                core=self.core,
                max_iterations=max_iterations,
            )
            return await run_mode.start(
                name=task_description,
                description=None,
                context={"project_id": project_id} if project_id else {},
            )
        except Exception as e:
            logger.error(f"Error running task: {str(e)}")
            return {
                "error": str(e),
                "message": str(e),
                "iterations": 0,
                "status": "error",
                "completion_type": "error",
            }

    async def resume_with_clarification(
        self,
        task_id: str,
        answer: str,
        answered_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Answer the latest open clarification and resume the task through RunMode."""
        try:
            run_mode = RunMode(core=self.core)
            return await run_mode.resume_with_clarification(
                task_id=task_id,
                answer=answer,
                answered_by=answered_by,
            )
        except Exception as e:
            logger.error(f"Error resuming task clarification: {str(e)}")
            return {
                "error": str(e),
                "message": str(e),
                "status": "error",
                "completion_type": "error",
            }

    def get_health(self) -> Dict[str, Any]:
        """Get health status of the API.

        Returns:
            Health status information
        """
        try:
            return {
                "status": "healthy",
                "core_initialized": self.core is not None,
                "api_client_ready": (
                    self.core.api_client is not None if self.core else False
                ),
                "tool_manager_ready": (
                    self.core.tool_manager is not None if self.core else False
                ),
                "conversation_manager_ready": (
                    self.core.conversation_manager is not None if self.core else False
                ),
            }
        except Exception as e:
            return {"status": "unhealthy", "error": str(e)}
