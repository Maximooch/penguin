"""Noninteractive, resource-bound MCP authentication for a signed-in operator."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from typing import TYPE_CHECKING, Any

import httpx
from mcp.client.auth.oauth2 import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import ProtectedResourceMetadata

from penguin.integrations.mcp.oauth_config import OAuthRequired
from penguin.integrations.mcp.oauth_flow import (
    private_exchange,
    send_bounded,
    validate_token_request,
)
from penguin.integrations.mcp.oauth_storage import GrantStore, SDKStorage, endpoint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from contextlib import AsyncExitStack

    from penguin.integrations.mcp.config import MCPServerConfig

__all__ = ["open_oauth_streams", "resource_client"]


class _RuntimeAuth(httpx.Auth):
    """Use the SDK only for attaching a grant or refreshing an expired token.

    Never return a resource response to the SDK's interactive authorization
    generator. A 401 or insufficient scope needs a new operator decision.
    """

    def __init__(
        self,
        server: MCPServerConfig,
        store: GrantStore,
        grant_id: str,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        self.server = server
        self.store = store
        self.grant_id = grant_id
        self.transport = transport
        self._lock = asyncio.Lock()
        self._invalid = False

    async def _attach(self, request: httpx.Request) -> None:
        url = endpoint(self.server.url)
        if (
            self._invalid
            or request.url != url
            or request.headers.get("host") != url.netloc.decode("ascii")
            or request.method not in {"POST", "GET", "DELETE"}
            or "authorization" in request.headers
        ):
            raise OAuthRequired("OAuth is restricted to the configured MCP resource")
        request.headers.pop("cookie", None)
        previous = await asyncio.to_thread(self.store.read)
        if not previous or previous.get("grant_id") != self.grant_id:
            raise OAuthRequired("MCP OAuth grant was changed or removed")
        storage, metadata = await SDKStorage.restore(self.server, previous)
        provider = OAuthClientProvider(
            server_url=self.server.url,
            client_metadata=storage.client,
            storage=storage,
        )
        provider.context.oauth_metadata = metadata
        provider.context.auth_server_url = self.server.oauth.issuer
        provider.context.protected_resource_metadata = ProtectedResourceMetadata(
            resource=self.server.url, authorization_servers=[self.server.oauth.issuer]
        )
        # The SDK's TokenStorage only holds relative expiry. Restore the original
        # absolute deadline so reconnecting cannot extend an access token's life.
        provider.context.token_expiry_time = storage.expires_at
        async with aclosing(provider.async_auth_flow(request)) as flow:
            outgoing = await anext(flow)
            if outgoing is not request:
                validate_token_request(outgoing, storage, metadata, refresh=True)
                async with httpx.AsyncClient(
                    timeout=self.server.startup_timeout_sec,
                    trust_env=False,
                    transport=self.transport,
                ) as client:
                    response = await send_bounded(client, outgoing)
                if response.status_code != 200:
                    raise OAuthRequired("MCP token refresh was rejected")
                outgoing = await flow.asend(response)
                if outgoing is not request or not request.headers.get("authorization"):
                    raise OAuthRequired("Invalid MCP token refresh")
                await asyncio.to_thread(
                    self.store.save, storage.record(metadata), previous
                )
            if not request.headers.get("authorization"):
                raise OAuthRequired("MCP OAuth token expired")

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        async with self._lock:
            try:
                with private_exchange():
                    await self._attach(request)
            except Exception:
                self._invalid = True
                raise OAuthRequired("MCP OAuth needs operator sign-in") from None
        # A persistent SSE stream must not hold the refresh lock.
        response = yield request
        if response.status_code in (401, 403) or response.is_redirect:
            self._invalid = True
            await response.aclose()
            raise OAuthRequired("MCP server rejected the stored grant")


async def resource_client(
    server: MCPServerConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Open only a pre-authorized connection, ignoring ambient proxy settings."""
    store = GrantStore(server)
    record = await asyncio.to_thread(store.read)
    grant_id = record.get("grant_id") if record else None
    if not isinstance(grant_id, str) or not grant_id:
        raise OAuthRequired("MCP OAuth needs operator sign-in")
    return httpx.AsyncClient(
        transport=transport,
        auth=_RuntimeAuth(server, store, grant_id, transport),
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(server.startup_timeout_sec, read=server.tool_timeout_sec),
    )


async def open_oauth_streams(
    server: MCPServerConfig, stack: AsyncExitStack
) -> tuple[Any, Any]:
    """Give one SDK transport ownership of its authenticated HTTP connection."""
    client = await stack.enter_async_context(await resource_client(server))
    read_stream, write_stream, _ = await stack.enter_async_context(
        streamable_http_client(server.url, http_client=client)
    )
    return read_stream, write_stream
