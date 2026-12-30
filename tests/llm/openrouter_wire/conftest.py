"""Exercise the real gateway with a fail-closed, credential-free transport."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
import pytest_asyncio

from .fake_openrouter import RouterWire

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest_asyncio.fixture(params=[False, True], ids=["sdk", "direct"])
async def wire(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RouterWire]:
    """Run every scenario through both transports, with no external network."""

    async def forbid_network(*_: object) -> None:
        pytest.fail("An OpenRouter test attempted a live request")

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", forbid_network
    )
    for key in (
        "PENGUIN_OPENROUTER_STREAM_CHUNK_TIMEOUT_SECONDS",
        "PENGUIN_OPENROUTER_STREAM_TOTAL_TIMEOUT_SECONDS",
        "PENGUIN_CATALOG_MAX_OUTPUT_TOKENS_CAP",
    ):
        monkeypatch.delenv(key, raising=False)
    fixture = RouterWire(direct=request.param)
    async with fixture.http:
        fixture.configure(monkeypatch)
        yield fixture
        assert not fixture.http.is_closed, "Caller owns the injected HTTP client"
        assert not fixture.responses, "Gateway stopped before the scripted response"
