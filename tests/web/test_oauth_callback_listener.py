"""Loopback callback endpoints follow the authorized redirect for SM-49."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.web.services import oauth_listener, provider_auth


def _server(address: str = "127.0.0.1", port: int = 1455) -> Mock:
    socket = Mock()
    socket.getsockname.return_value = (address, port)
    server = Mock(sockets=[socket])
    server.is_serving.return_value = True
    server.wait_closed = AsyncMock()
    server.start_serving = AsyncMock()
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri",
    [
        "http://example.org:1455/auth/callback",
        "http://localhost.example.org:1455/auth/callback",
        "http://0.0.0.0:1455/auth/callback",
        "http://[::]:1455/auth/callback",
        "http://localhost:1455/other",
        "http://localhost/auth/callback",
        "http://user@localhost:1455/auth/callback",
        "http://localhost:0/auth/callback",
        "http://localhost:65536/auth/callback",
        "http://localhost:no/auth/callback",
        "http://localhost:1455/auth/callback?x=y",
        "https://localhost:1455/auth/callback",
        "http://[bad:1455/auth/callback",
    ],
)
async def test_invalid_redirect_never_opens_a_socket(
    uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = AsyncMock()
    monkeypatch.setattr(asyncio, "start_server", start)
    assert not await oauth_listener.OAuthListener().ensure(uri, AsyncMock())
    start.assert_not_called()


@pytest.mark.asyncio
async def test_listener_reuse_requires_host_port_and_liveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = [
        _server(),
        _server(),
        _server("::1"),
        _server("::1", 1456),
        _server("::1", 1456),
    ]
    start = AsyncMock(side_effect=servers)
    monkeypatch.setattr(asyncio, "start_server", start)
    listener = oauth_listener.OAuthListener()
    handler = AsyncMock()
    uri = "http://localhost:1455/auth/callback"
    assert all(await asyncio.gather(*(listener.ensure(uri, handler) for _ in range(5))))
    assert start.await_count == 1
    assert await listener.ensure("http://127.0.0.1:1455/auth/callback", handler)
    assert await listener.ensure("http://[::1]:1455/auth/callback", handler)
    assert await listener.ensure("http://[::1]:1456/auth/callback", handler)
    servers[-2].is_serving.return_value = False
    assert await listener.ensure("http://[::1]:1456/auth/callback", handler)
    await listener.close()
    await listener.close()
    assert [(c.kwargs["host"], c.kwargs["port"]) for c in start.await_args_list] == [
        ("localhost", 1455),
        ("127.0.0.1", 1455),
        ("::1", 1455),
        ("::1", 1456),
        ("::1", 1456),
    ]
    for server in servers:
        server.close.assert_called_once()
        server.wait_closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_failure_falls_back_to_manual_and_can_be_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = _server("192.0.2.1")
    failed = _server()
    failed.start_serving.side_effect = OSError("failed after bind")
    ok = _server()
    start = AsyncMock(side_effect=[OSError("busy"), bad, failed, ok])
    monkeypatch.setattr(asyncio, "start_server", start)
    monkeypatch.delenv("PENGUIN_OPENAI_OAUTH_REDIRECT_URI", raising=False)
    try:
        for _ in range(3):
            auth, pending = await provider_auth._openai_authorize_browser_flow(
                provider_id="openai", method_index=0
            )
            assert auth["method"] == "code" and "callback_future" not in pending
        auth, pending = await provider_auth._openai_authorize_browser_flow(
            provider_id="openai", method_index=0
        )
        assert auth["method"] == "auto"
        assert pending["callback_future"].get_loop() == asyncio.get_running_loop()
        bad.start_serving.assert_not_called()
        for server in (bad, failed):
            server.close.assert_called_once()
    finally:
        await oauth_listener.close_callback_listener()
    ok.close.assert_called_once()


@pytest.mark.asyncio
async def test_real_loopback_listener_releases_port_after_shutdown(
    unused_tcp_port: int,
) -> None:
    uri = f"http://127.0.0.1:{unused_tcp_port}/auth/callback"
    try:
        assert await provider_auth._ensure_openai_browser_callback_server(uri)
        reader, writer = await asyncio.open_connection("127.0.0.1", unused_tcp_port)
        try:
            writer.write(b"GET /unrelated HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            answer = await asyncio.wait_for(reader.read(), timeout=2)
            assert answer.startswith(b"HTTP/1.1 404")
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await oauth_listener.close_callback_listener()
    with pytest.raises(OSError):
        await asyncio.wait_for(asyncio.open_connection("127.0.0.1", unused_tcp_port), 5)
