"""Local grant binding, SDK token validation and atomic credential rotation."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
from mcp.shared.auth import OAuthClientInformationFull, OAuthMetadata, OAuthToken

from penguin.integrations.mcp.oauth_config import OAuthRequired, https_endpoint

if TYPE_CHECKING:
    from penguin.integrations.mcp.config import MCPServerConfig
    from penguin.security.desktop_store import DesktopStore

__all__ = ["GrantStore", "SDKStorage", "endpoint", "validate_metadata"]


def endpoint(url: str) -> httpx.URL:
    """Treat a missing path as '/' while keeping issuer tenant paths exact."""
    parsed = httpx.URL(https_endpoint(url))
    return parsed.copy_with(path=parsed.path or "/")


def validate_metadata(server: MCPServerConfig, metadata: OAuthMetadata) -> None:
    """Require pinned, distinct, same-issuer endpoints and PKCE S256."""
    policy = server.oauth
    if policy is None or endpoint(str(metadata.issuer)) != endpoint(policy.issuer):
        raise OAuthRequired("OAuth issuer did not match the configured issuer")
    endpoints = {
        endpoint(str(value))
        for value in (
            metadata.authorization_endpoint,
            metadata.token_endpoint,
            metadata.registration_endpoint,
        )
    }
    issuer = endpoint(policy.issuer)
    if (
        len(endpoints) != 3
        or endpoint(server.url) in endpoints
        or any(
            (item.host, item.port) != (issuer.host, issuer.port) for item in endpoints
        )
        or "S256" not in (metadata.code_challenge_methods_supported or ())
    ):
        raise OAuthRequired("OAuth metadata does not meet the configured policy")


@dataclass(repr=False)
class SDKStorage:
    """Stage SDK changes privately until the complete exchange is validated."""

    server: MCPServerConfig
    redirect_uri: str
    client: OAuthClientInformationFull | None = None
    tokens: OAuthToken | None = None
    expires_at: float | None = None
    grant_id: str = field(default_factory=lambda: uuid4().hex)

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        if (
            not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", tokens.access_token)
            or (tokens.expires_in is not None and tokens.expires_in <= 0)
            or (tokens.refresh_token is not None and not tokens.refresh_token)
        ):
            raise OAuthRequired("Invalid OAuth token")
        if tokens.scope is not None:
            self.server.oauth.check_scope(tokens.scope)
        if self.tokens and tokens.refresh_token is None:
            tokens = tokens.model_copy(
                update={"refresh_token": self.tokens.refresh_token}
            )
        self.tokens = tokens
        self.expires_at = time.time() + tokens.expires_in if tokens.expires_in else None

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        if (
            not client_info.client_id
            or client_info.client_secret
            or client_info.token_endpoint_auth_method != "none"
            or not client_info.issuer
            or endpoint(client_info.issuer) != endpoint(self.server.oauth.issuer)
            or [str(uri) for uri in client_info.redirect_uris or ()]
            != [self.redirect_uri]
        ):
            raise OAuthRequired("Invalid public OAuth registration")
        if client_info.scope is not None:
            self.server.oauth.check_scope(client_info.scope)
        self.client = client_info

    def record(self, metadata: OAuthMetadata) -> dict[str, Any]:
        """Serialize only the fields used to refresh this exact grant."""
        validate_metadata(self.server, metadata)
        if not self.client or not self.tokens:
            raise OAuthRequired("Incomplete OAuth exchange")
        return {
            "grant_id": self.grant_id,
            "redirect_uri": self.redirect_uri,
            "expires_at": self.expires_at,
            "tokens": self.tokens.model_dump(mode="json"),
            "client": self.client.model_dump(
                mode="json",
                include={
                    "client_id",
                    "issuer",
                    "redirect_uris",
                    "token_endpoint_auth_method",
                    "scope",
                    "grant_types",
                    "response_types",
                },
            ),
            "metadata": metadata.model_dump(
                mode="json",
                include={
                    "issuer",
                    "authorization_endpoint",
                    "token_endpoint",
                    "registration_endpoint",
                    "code_challenge_methods_supported",
                },
            ),
        }

    @classmethod
    async def restore(
        cls, server: MCPServerConfig, record: dict[str, Any]
    ) -> tuple[SDKStorage, OAuthMetadata]:
        """Fail closed on corrupted or partially migrated encrypted records."""
        metadata = OAuthMetadata.model_validate(record["metadata"])
        validate_metadata(server, metadata)
        storage = cls(server, record["redirect_uri"], grant_id=record["grant_id"])
        await storage.set_client_info(
            OAuthClientInformationFull.model_validate(record["client"])
        )
        await storage.set_tokens(OAuthToken.model_validate(record["tokens"]))
        expires = record["expires_at"]
        if expires is not None and (not math.isfinite(expires) or expires <= 0):
            raise OAuthRequired("Invalid OAuth expiration")
        if expires is None and storage.tokens.expires_in is not None:
            raise OAuthRequired("Missing OAuth expiration")
        storage.expires_at = expires
        return storage, metadata


def _desktop_store(key: str) -> DesktopStore:
    """Load optional desktop dependencies only for an operator OAuth server."""
    from penguin.config_paths import get_user_config_path
    from penguin.security.desktop_store import DesktopStore

    directory = get_user_config_path().parent / "mcp-oauth"
    return DesktopStore(directory / f"{key}.bin", namespace="mcp-oauth")


class GrantStore:
    """Bind one encrypted desktop record to the complete authorization policy."""

    def __init__(self, server: MCPServerConfig) -> None:
        if "issuer" not in getattr(OAuthClientInformationFull, "model_fields", {}):
            raise OAuthRequired(
                "MCP OAuth needs an SDK with issuer binding (mcp>=1.30,<2)"
            )
        if server.oauth is None:
            raise OAuthRequired("MCP server does not use OAuth")
        binding = json.dumps(
            [server.name, server.url, server.oauth.issuer, sorted(server.oauth.scopes)]
        ).encode()
        self._key = hashlib.sha256(binding).hexdigest()
        try:
            self._store = _desktop_store(self._key)
        except Exception:
            raise OAuthRequired(
                "A protected desktop credential store is required"
            ) from None

    def check_available(self) -> None:
        """Require usable desktop protection before launching any login."""
        try:
            self._store.check_available()
        except Exception:
            raise OAuthRequired(
                "A protected desktop credential store is required"
            ) from None

    def _envelope(self) -> dict[str, Any] | None:
        """Return a validated envelope. Never consult alternate credential sources."""
        try:
            row = self._store.read()
            if row is None:
                return None
            if (
                row["binding"] != self._key
                or row["version"] != 1
                or not row["revision"]
            ):
                raise ValueError("Invalid OAuth record")
            return row
        except Exception:
            raise OAuthRequired("Could not read protected MCP credentials") from None

    def read(self) -> dict[str, Any] | None:
        """An unfinished authorization is never a usable grant."""
        row = self._envelope()
        return None if row and row.get("pending") else row

    def start_login(self) -> dict[str, Any]:
        """Reserve a revision so logout can revoke even the first pending login."""
        self.check_available()
        try:
            with self._store.transaction():
                previous = self._envelope()
                if previous and not previous.get("pending"):
                    return previous
                marker = {
                    "pending": True,
                    "version": 1,
                    "binding": self._key,
                    "revision": uuid4().hex,
                }
                self._store.write(marker)
                return marker
        except Exception:
            raise OAuthRequired("Could not start protected MCP sign-in") from None

    def finish_login(self, previous: dict[str, Any]) -> None:
        """Remove a failed attempt without affecting a newer login or grant."""
        if not previous.get("pending"):
            return
        try:
            with self._store.transaction():
                if self._envelope() == previous:
                    self._store.delete()
        except Exception:
            raise OAuthRequired("Could not clean up pending MCP sign-in") from None

    def save(self, data: dict[str, Any], previous: dict[str, Any]) -> None:
        """A stale login or refresh must not resurrect a revoked credential."""
        try:
            with self._store.transaction():
                current = self._envelope()
                if (current or {}).get("revision") != previous["revision"]:
                    raise OAuthRequired(
                        "OAuth credentials changed during authorization"
                    )
                self._store.write(
                    {
                        **data,
                        "binding": self._key,
                        "version": 1,
                        "revision": uuid4().hex,
                    }
                )
        except OAuthRequired:
            raise
        except Exception:
            raise OAuthRequired("Could not save protected MCP credentials") from None

    def delete(self) -> None:
        """Forget the local registration and all of its tokens."""
        try:
            self._store.delete()
        except Exception:
            raise OAuthRequired("Could not remove protected MCP credentials") from None
