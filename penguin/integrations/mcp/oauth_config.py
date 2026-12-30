"""Explicit OAuth authority for one operator-configured HTTPS MCP resource."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = ["OAuthConfig", "OAuthRequired", "https_endpoint"]


class OAuthRequired(RuntimeError):
    """Authentication needs an explicit operator action, never a background retry."""


def https_endpoint(value: object) -> str:
    """Require an exact HTTPS URL without embedded credentials or redirects."""
    if not isinstance(value, str) or not re.fullmatch(r"https://[!-~]+", value):
        raise ValueError("MCP OAuth requires an HTTPS endpoint")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError("Invalid MCP OAuth endpoint") from None
    if (
        not parts.hostname
        or port == 0
        or parts.username is not None
        or any(char in value for char in ("\\", "#", "?", "%"))
        or set(parts.path.split("/")) & {".", ".."}
    ):
        raise ValueError("Invalid MCP OAuth endpoint")
    return value


@dataclass(frozen=True)
class OAuthConfig:
    """Pin the authorization server and requested grant to the operator's policy."""

    issuer: str
    scopes: tuple[str, ...]

    def __post_init__(self) -> None:
        https_endpoint(self.issuer)
        if (
            not isinstance(self.scopes, tuple)
            or not self.scopes
            or not all(
                isinstance(scope, str)
                and re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]{1,256}", scope)
                for scope in self.scopes
            )
            or len(set(self.scopes)) != len(self.scopes)
        ):
            raise ValueError("MCP OAuth requires a list of unique, nonempty scopes")

    @classmethod
    def parse(cls, raw: object) -> OAuthConfig | None:
        """Only a complete OAuth declaration can opt into desktop credentials."""
        if raw is None or raw is False:
            return None
        if (
            not isinstance(raw, dict)
            or set(raw) != {"issuer", "scopes"}
            or not isinstance(raw["scopes"], list)
        ):
            raise ValueError("MCP OAuth requires exactly issuer and scopes")
        return cls(raw["issuer"], tuple(raw["scopes"]))

    def check_scope(self, scope: str | None) -> None:
        """Never register or accept a broader or different scope set."""
        if not isinstance(scope, str) or sorted(scope.split(" ")) != sorted(
            self.scopes
        ):
            raise OAuthRequired("MCP OAuth scope changed")
