"""Run the MCP SDK's public-client flow only within an operator's pinned grant."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import aclosing, contextmanager
from typing import TYPE_CHECKING, Protocol
from urllib.parse import parse_qs

import httpx
from mcp.client.auth.oauth2 import OAuthClientProvider
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
)
from mcp.shared.auth import (
    OAuthClientMetadata,
    OAuthMetadata,
    ProtectedResourceMetadata,
)

from penguin.integrations.mcp.oauth_config import OAuthRequired
from penguin.integrations.mcp.oauth_storage import (
    GrantStore,
    SDKStorage,
    endpoint,
    validate_metadata,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.integrations.mcp.config import MCPServerConfig

__all__ = ["LoginCallback", "authorize"]

_MAX_RESPONSE = 1024 * 1024
_PROTOCOL = "2025-06-18"


class LoginCallback(Protocol):
    """Loopback interaction owned by the separate desktop login command."""

    uri: str

    async def open(self, url: str) -> None: ...

    async def receive(self) -> tuple[str, str]: ...


@contextmanager
def private_exchange() -> Iterator[None]:
    """The SDK can log raw OAuth errors and state. Filter just this task."""
    owner = asyncio.current_task()

    class Private(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            try:
                return asyncio.current_task() is not owner
            except RuntimeError:
                return True

    guard = Private()
    loggers = [
        logging.getLogger(name)
        for name in (
            "mcp.client.auth.oauth2",
            "mcp.client.auth.utils",
            "httpx",
            "httpcore.http11",
            "httpcore.http2",
        )
    ]
    for logger in loggers:
        logger.addFilter(guard)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(guard)


async def send_bounded(
    client: httpx.AsyncClient, request: httpx.Request
) -> httpx.Response:
    """Never follow an OAuth redirect or buffer an unbounded login response."""
    request.headers["Accept-Encoding"] = "identity"
    response = await client.send(request, stream=True, follow_redirects=False)
    try:
        if (
            response.is_redirect
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise OAuthRequired("Unsupported OAuth response")
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > _MAX_RESPONSE:
                raise OAuthRequired("OAuth response too large")
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            content=bytes(data),
            request=request,
        )
    finally:
        await response.aclose()


def _fields(value: str) -> dict[str, str]:
    fields = parse_qs(value, strict_parsing=True, keep_blank_values=True)
    if any(len(items) != 1 or not items[0] for items in fields.values()):
        raise OAuthRequired("Invalid OAuth parameters")
    return {key: items[0] for key, items in fields.items()}


def validate_token_request(
    request: httpx.Request,
    storage: SDKStorage,
    metadata: OAuthMetadata,
    *,
    refresh: bool,
) -> None:
    """Only the pinned issuer may receive a code or refresh token."""
    form = _fields(request.content.decode("ascii"))
    if (
        request.method != "POST"
        or request.url != endpoint(str(metadata.token_endpoint))
        or request.headers.get("authorization")
        or not storage.client
        or form.get("client_id") != storage.client.client_id
        or endpoint(form["resource"]) != endpoint(storage.server.url)
    ):
        raise OAuthRequired("Invalid OAuth token destination")
    if refresh:
        if (
            form.get("grant_type") != "refresh_token"
            or not storage.tokens
            or form.get("refresh_token") != storage.tokens.refresh_token
            or not form.get("refresh_token")
        ):
            raise OAuthRequired("Invalid OAuth refresh")
    elif (
        form.get("grant_type") != "authorization_code"
        or not form.get("code")
        or not form.get("code_verifier")
        or form.get("redirect_uri") != storage.redirect_uri
    ):
        raise OAuthRequired("Invalid OAuth authorization code exchange")


class _Login:
    """Constrain every request yielded by the SDK before it reaches the network."""

    def __init__(self, server: MCPServerConfig, callback: LoginCallback) -> None:
        self.server = server
        self.callback = callback
        self.storage = SDKStorage(server, callback.uri)
        self.metadata: OAuthMetadata | None = None
        self.resource_verified = False
        self.resource_urls = {
            endpoint(url)
            for url in build_protected_resource_metadata_discovery_urls(
                None, server.url
            )
        }
        self.issuer_urls = {
            endpoint(url)
            for url in build_oauth_authorization_server_metadata_discovery_urls(
                server.oauth.issuer, server.url
            )
        }

    async def redirect(self, url: str) -> None:
        """Verify the SDK-generated PKCE redirect before opening a browser."""
        base, _, query = url.partition("?")
        fields = _fields(query)
        self.server.oauth.check_scope(fields.get("scope"))
        if (
            not self.metadata
            or endpoint(base) != endpoint(str(self.metadata.authorization_endpoint))
            or not self.storage.client
            or fields.get("client_id") != self.storage.client.client_id
            or fields.get("redirect_uri") != self.callback.uri
            or fields.get("response_type") != "code"
            or fields.get("code_challenge_method") != "S256"
            or not fields.get("code_challenge")
            or not fields.get("state")
            or endpoint(fields["resource"]) != endpoint(self.server.url)
        ):
            raise OAuthRequired("Untrusted OAuth authorization request")
        await self.callback.open(url)

    async def discovery(
        self, client: httpx.AsyncClient, request: httpx.Request
    ) -> httpx.Response:
        """Require resource metadata and the configured authorization server."""
        allowed = self.issuer_urls if self.resource_verified else self.resource_urls
        if self.metadata or request.url not in allowed:
            raise OAuthRequired("Unexpected OAuth discovery URL")
        response = await send_bounded(client, request)
        if response.status_code == 404:
            return response
        if response.status_code != 200:
            raise OAuthRequired("OAuth metadata unavailable")
        if not self.resource_verified:
            resource = ProtectedResourceMetadata.model_validate_json(response.content)
            if (
                endpoint(str(resource.resource)) != endpoint(self.server.url)
                or not resource.authorization_servers
                or endpoint(str(resource.authorization_servers[0]))
                != endpoint(self.server.oauth.issuer)
            ):
                raise OAuthRequired("Unexpected OAuth resource or issuer")
            self.resource_verified = True
        else:
            self.metadata = OAuthMetadata.model_validate_json(response.content)
            validate_metadata(self.server, self.metadata)
        return response

    async def step(
        self, client: httpx.AsyncClient, request: httpx.Request
    ) -> httpx.Response:
        if request.method == "GET":
            return await self.discovery(client, request)
        if not self.metadata or request.method != "POST":
            raise OAuthRequired("Missing trusted OAuth metadata")
        if not self.storage.client:
            if request.url != endpoint(str(self.metadata.registration_endpoint)):
                raise OAuthRequired("Unexpected OAuth registration URL")
            params = json.loads(request.content)
            self.server.oauth.check_scope(params.get("scope"))
            if params.get("token_endpoint_auth_method") != "none" or params.get(
                "redirect_uris"
            ) != [self.callback.uri]:
                raise OAuthRequired("Only public loopback clients are supported")
        else:
            validate_token_request(request, self.storage, self.metadata, refresh=False)
        response = await send_bounded(client, request)
        if response.status_code not in (200, 201):
            raise OAuthRequired("OAuth registration or token exchange failed")
        return response

    async def run(self, transport: httpx.AsyncBaseTransport | None) -> None:
        store = GrantStore(self.server)
        previous = await asyncio.to_thread(store.start_login)
        try:
            await self.exchange(transport)
            record = self.storage.record(self.metadata)
            await asyncio.to_thread(store.save, record, previous)
        finally:
            await asyncio.to_thread(store.finish_login, previous)

    async def exchange(self, transport: httpx.AsyncBaseTransport | None) -> None:
        """Obtain a verified grant before committing anything to the vault."""
        metadata = OAuthClientMetadata(
            client_name="Penguin",
            redirect_uris=[self.callback.uri],
            token_endpoint_auth_method="none",
            scope=" ".join(self.server.oauth.scopes),
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
        )
        provider = OAuthClientProvider(
            server_url=self.server.url,
            client_metadata=metadata,
            storage=self.storage,
            redirect_handler=self.redirect,
            callback_handler=self.callback.receive,
        )
        request = httpx.Request(
            "POST",
            self.server.url,
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": _PROTOCOL,
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": _PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "Penguin", "version": "1"},
                },
            },
        )
        async with (
            httpx.AsyncClient(
                transport=transport, trust_env=False, timeout=15.0
            ) as client,
            aclosing(provider.async_auth_flow(request)) as flow,
        ):
            if await anext(flow) is not request:
                raise OAuthRequired("Unexpected OAuth initialization")
            response = await send_bounded(client, request)
            if response.status_code != 401:
                raise OAuthRequired("The server did not request authentication")
            for _ in range(12):
                outgoing = await flow.asend(response)
                if outgoing is request:
                    # The SDK is ready to retry. Real sessions are opened separately.
                    if not self.metadata or not self.storage.tokens:
                        raise OAuthRequired("Missing OAuth tokens")
                    break
                response = await self.step(client, outgoing)
            else:
                raise OAuthRequired("Too many OAuth requests")


async def authorize(
    server: MCPServerConfig,
    callback: LoginCallback,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Authorize one configured MCP server without exposing any SDK error body."""
    if not server.oauth or not server.enabled:
        raise OAuthRequired("Choose an enabled OAuth server")
    try:

        async def run() -> None:
            with private_exchange():
                await _Login(server, callback).run(transport)

        await asyncio.wait_for(run(), timeout=180)
    except OAuthRequired:
        raise
    except asyncio.TimeoutError:
        raise OAuthRequired("MCP OAuth sign-in timed out") from None
    except Exception:
        raise OAuthRequired("MCP OAuth sign-in failed") from None
