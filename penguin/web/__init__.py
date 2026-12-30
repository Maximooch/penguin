"""Public web entry points, loaded only when requested by the caller."""

from __future__ import annotations

from functools import lru_cache
from importlib import import_module
from typing import TYPE_CHECKING, Any

from penguin.constants import DEFAULT_WEB_PORT

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .app import PenguinAPI, create_app
    from .routes import router as api_router
    from .server import main, start_server

__all__ = [
    "PenguinAPI",
    "PenguinWeb",
    "api_router",
    "create_app",
    "get_web_app",
    "main",
    "start_server",
]

# Loading a service during PenguinCore initialization must not eagerly import
# app.py, which needs the fully initialized PenguinCore class.
_EXPORTS = {
    "PenguinAPI": (".app", "PenguinAPI"),
    "create_app": (".app", "create_app"),
    "api_router": (".routes", "router"),
    "main": (".server", "main"),
    "start_server": (".server", "start_server"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module, attribute = target
    return getattr(import_module(module, __name__), attribute)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


@lru_cache(maxsize=1)
def _shared_app() -> FastAPI:
    from .app import create_app

    return create_app()


def get_web_app() -> FastAPI | None:
    """Return the shared web application if web dependencies are installed."""
    try:
        return _shared_app()
    except ModuleNotFoundError as exc:
        if exc.name not in {"fastapi", "starlette", "uvicorn"}:
            raise
        return None


class PenguinWeb:
    """Run the shared web application with a chosen host and port."""

    def __init__(self, host: str = "localhost", port: int = DEFAULT_WEB_PORT) -> None:
        self.host = host
        self.port = port
        self.app = get_web_app()
        if self.app is None:
            raise ImportError("Penguin web dependencies are unavailable")

    def run(self, **kwargs: Any) -> None:
        """Run the web server using Uvicorn."""
        import uvicorn

        from .server import _trusted_proxies, validate_startup_security

        validate_startup_security(self.host)
        proxies = _trusted_proxies(kwargs.get("forwarded_allow_ips"))
        kwargs["forwarded_allow_ips"] = proxies
        kwargs["proxy_headers"] = bool(proxies) and kwargs.get("proxy_headers", True)
        uvicorn.run(self.app, host=self.host, port=self.port, **kwargs)
