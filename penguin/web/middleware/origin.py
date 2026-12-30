"""Origin checks shared by browser bootstrap and WebSocket admission."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection

__all__ = ["browser_origin"]


def _origin(value: str) -> tuple[str, str, int]:
    if not value.isascii() or any(
        ord(char) <= 32 or ord(char) == 127 for char in value
    ):
        raise ValueError("Invalid origin")
    parts = urlsplit(value)
    if (
        parts.scheme not in {"https", "http"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
        or parts.netloc.endswith(":")
        or "?" in value
        or "#" in value
        or "\\" in value
        or parts.port == 0
    ):
        raise ValueError("Invalid origin")
    return (
        parts.scheme,
        parts.hostname,
        parts.port or (443 if parts.scheme == "https" else 80),
    )


def browser_origin(connection: HTTPConnection) -> str:
    """Bind a browser to its own HTTP origin, including default port normalization.

    Header clients need not send Origin. A browser-supplied Origin must match
    the request URL, independent of the more permissive CORS read policy.
    """
    headers = connection.headers
    sites = headers.getlist("sec-fetch-site")
    origins = headers.getlist("origin")
    if (
        len(origins) > 1
        or len(headers.getlist("host")) > 1
        or (sites and sites != ["same-origin"])
    ):
        raise ValueError("Invalid origin")
    scheme = {"ws": "http", "wss": "https"}.get(
        connection.url.scheme, connection.url.scheme
    )
    target = _origin(f"{scheme}://{connection.url.netloc}")
    if origins and _origin(origins[0]) != target:
        raise ValueError("Origin mismatch")
    protocol, host, port = target
    authority = f"[{host}]" if ":" in host else host
    return f"{protocol}://{authority}:{port}"
