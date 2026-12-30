"""Shared local auth helpers for Penguin browser and TUI bootstrap flows."""

from __future__ import annotations

import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from penguin.auth_storage import auth_directory, check_auth_file
from penguin.constants import DEFAULT_WEB_PORT

if TYPE_CHECKING:
    from collections.abc import Mapping

LOCAL_AUTH_CACHE_DIR_ENV = "PENGUIN_LOCAL_AUTH_CACHE_DIR"
WEB_AUTH_ENABLED_ENV = "PENGUIN_AUTH_ENABLED"
_MAX_TOKEN_BYTES = 4096

__all__ = [
    "WEB_AUTH_ENABLED_ENV",
    "is_web_auth_enabled",
    "local_auth_token_path",
    "read_local_auth_token",
    "write_local_auth_token",
]


def is_web_auth_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return whether Penguin web auth should be enabled.

    Web auth is protected-by-default. Only explicit false-like values disable it.
    """
    source = os.environ if env is None else env
    raw = source.get(WEB_AUTH_ENABLED_ENV, "")
    normalized = raw.strip().lower()
    if not normalized:
        return True
    return normalized not in {"0", "false", "no", "off"}


def _normalize_local_auth_host(host: str) -> str:
    normalized = (host or "").strip().lower()
    if normalized in {"", "localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return "127.0.0.1"
    if not re.fullmatch(r"[-a-z0-9_:.%]{1,240}", normalized):
        raise ValueError("Invalid local authentication host")
    return normalized.replace(":", "_")


def _local_auth_cache_dir() -> Path:
    raw = os.getenv(LOCAL_AUTH_CACHE_DIR_ENV, "").strip()
    if raw:
        return Path(raw).expanduser().absolute()
    return Path.home() / ".cache" / "penguin" / "auth"


def local_auth_token_path(
    base_url: str | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> Path:
    """Return the cache path for a loopback Penguin startup token."""
    if base_url:
        parsed = urlparse(base_url)
        host = parsed.hostname or host or "127.0.0.1"
        port = parsed.port or port or DEFAULT_WEB_PORT
    else:
        host = host or os.getenv("HOST", "127.0.0.1")
        port = port or int(os.getenv("PORT", str(DEFAULT_WEB_PORT)))

    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid local authentication port")
    cache_dir = _local_auth_cache_dir()
    return cache_dir / f"{_normalize_local_auth_host(host)}-{port}.token"


def read_local_auth_token(
    base_url: str | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> str | None:
    """Read a cached local startup token if one exists."""
    try:
        path = local_auth_token_path(base_url, host=host, port=port)
        auth_directory(path.parent, create=False)
        before = path.lstat()
        check_auth_file(before)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            current = os.fstat(source.fileno())
            check_auth_file(current)
            if not os.path.samestat(before, current):
                return None
            raw = source.read(_MAX_TOKEN_BYTES + 1)
        if len(raw) > _MAX_TOKEN_BYTES:
            return None
        token = raw.decode("ascii").strip()
    except (OSError, ValueError):
        return None
    return token if token and token.isprintable() else None


def write_local_auth_token(
    token: str,
    base_url: str | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> Path:
    """Persist a loopback Penguin startup token for local launcher reuse."""
    path = local_auth_token_path(base_url, host=host, port=port)
    token = token.strip()
    if (
        not token
        or len(token) > _MAX_TOKEN_BYTES
        or not token.isascii()
        or not token.isprintable()
    ):
        raise ValueError("Invalid local authentication token")
    auth_directory(path.parent, create=True)
    with suppress(FileNotFoundError):
        check_auth_file(path.lstat())
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".auth-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(token.encode("ascii"))
            output.flush()
            os.fsync(output.fileno())
        auth_directory(path.parent, create=False)
        os.replace(name, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name)
    return path
