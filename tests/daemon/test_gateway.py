"""Verify foreground app hooks, local auth handling and graceful shutdown."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi import FastAPI

from penguin.daemon.gateway import HEALTH_PATH, INSTANCE_HEADER, GatewayController
from penguin.daemon.state import DEFAULT_PORT, Layout, claim

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["ready", "failed"])
async def test_supervised_lifespan_preserves_startup_and_shutdown(
    layout: Layout, phase: str
) -> None:
    events = []

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, str]]:
        events.append("start")
        app.state.startup = SimpleNamespace(phase=phase)
        yield {"state": "original"}
        assert not any(
            task.get_name() == "penguin-daemon-control" and not task.done()
            for task in asyncio.all_tasks()
        )
        events.append("stop")

    app = FastAPI(lifespan=lifespan)
    app.add_api_route(HEALTH_PATH, lambda: {"ready": True})
    server = SimpleNamespace(should_exit=False)
    with claim(layout, "127.0.0.1", DEFAULT_PORT) as owner:
        controller = GatewayController(layout, owner)
        controller.configure(app, server)
        async with app.router.lifespan_context(app) as state:
            assert state == {"state": "original"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                health = await client.get(HEALTH_PATH)
                assert health.headers[INSTANCE_HEADER] == owner.instance_id
                assert INSTANCE_HEADER not in (await client.get("/other")).headers
            if phase == "ready":
                assert not server.should_exit
                layout.request_stop(owner.instance_id)

            async def exiting() -> None:
                while not server.should_exit:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(exiting(), timeout=2)
        assert controller.failed == (phase == "failed")
    assert events == ["start", "stop"]
    assert not layout.pid.exists()


def test_supervised_server_caches_auth_without_printing_secrets(
    layout: Layout, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import uvicorn

    from penguin.local_auth import read_local_auth_token
    from penguin.web import server

    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_WEB_LOG_ENABLED", "false")
    monkeypatch.setenv("PENGUIN_AUTH_STARTUP_TOKEN", "daemon-test-token")
    monkeypatch.delenv("PENGUIN_API_KEYS", raising=False)
    app = FastAPI()
    configured = []

    def serve(instance: uvicorn.Server, *, sockets: list) -> None:
        assert configured == [(app, instance)]
        port = sockets[0].getsockname()[1]
        assert read_local_auth_token(host="127.0.0.1", port=port) == "daemon-test-token"
        assert not instance.config.reload
        instance.started = True

    monkeypatch.setattr(uvicorn.Server, "run", serve)

    def create_app(*, gateway: bool) -> FastAPI:
        assert gateway
        return app

    monkeypatch.setattr(server, "create_app_factory", create_app)
    server.start_server(port=0, configure_gateway=lambda *pair: configured.append(pair))
    out = capsys.readouterr()
    assert "daemon-test-token" not in out.out + out.err
    assert "local_token=" not in out.out + out.err
    with pytest.raises(ValueError, match="reload"):
        server.start_server(port=0, debug=True, configure_gateway=lambda *_: None)
