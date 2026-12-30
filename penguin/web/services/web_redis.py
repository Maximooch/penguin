"""Optional synchronous Redis transport for atomic web admission checks."""

from __future__ import annotations

import hashlib
import os
import re
from ipaddress import ip_address
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from penguin.auth_storage import auth_directory, check_auth_file

from .web_admission import AdmissionUnavailable

__all__ = ["RedisAdmission", "configured_redis"]

_PREFIX = "PENGUIN_WEB_REDIS_"
_TIMEOUT = 0.75


def _password(filename: str) -> str | None:
    if not filename:
        return None
    path = Path(filename)
    if not path.is_absolute():
        raise ValueError("Expected an absolute Redis password-file path")
    auth_directory(path.parent, create=False)
    expected = path.lstat()
    check_auth_file(expected)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_NONBLOCK", 0)), "rb") as file:
        current = os.fstat(file.fileno())
        check_auth_file(current)
        if not os.path.samestat(expected, current):
            raise PermissionError("Redis password file changed")
        raw = file.read(4097)
    password = raw.decode("utf-8").rstrip("\r\n")
    if not password or len(raw) > 4096 or any(c in password for c in "\r\n\0"):
        raise ValueError("Invalid Redis password file")
    return password


def _connection_options(settings: dict[str, str]) -> dict[str, Any]:
    """Parse explicitly. Redis URL query parameters cannot override TLS or timeouts."""
    if settings.keys() - {"URL", "SCOPE", "USERNAME", "PASSWORD_FILE"}:
        raise ValueError("Unknown Redis setting")
    address = settings.get("URL", "")
    if (
        not address.isascii()
        or re.search(r"[\x00-\x20\x7f\\?#@%]", address)
        or len(address) > 512
    ):
        raise ValueError("Invalid Redis endpoint")
    parsed = urlsplit(address)
    host = parsed.hostname
    tls = parsed.scheme == "rediss"
    if (
        not host
        or parsed.scheme not in {"redis", "rediss"}
        or parsed.netloc.endswith(":")
        or parsed.port == 0
        or not re.fullmatch(r"/?[0-9]{0,5}", parsed.path)
    ):
        raise ValueError("Invalid Redis endpoint")
    if not tls:
        host = "127.0.0.1" if host == "localhost" else host
        if not ip_address(host).is_loopback:
            raise ValueError("Redis requires TLS outside loopback")
    username = settings.get("USERNAME", "") or None
    password = _password(settings.get("PASSWORD_FILE", ""))
    if username and (
        not re.fullmatch(r"[-a-zA-Z0-9._]{1,128}", username) or not password
    ):
        raise ValueError("Invalid Redis account")
    return {
        "host": host,
        "port": parsed.port or 6379,
        "db": int(parsed.path.strip("/") or "0"),
        "username": username,
        "password": password,
        "ssl": tls,
        "ssl_cert_reqs": "required",
        "ssl_check_hostname": True,
        "socket_connect_timeout": _TIMEOUT,
        "socket_timeout": _TIMEOUT,
        "max_connections": 16,
    }


def _connect(settings: dict[str, str]) -> Any:
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    return Redis(**_connection_options(settings), retry=Retry(NoBackoff(), 0))


class RedisAdmission:
    """One bounded, lazy connection pool per service using process-only settings."""

    def __init__(self, settings: dict[str, str]) -> None:
        self._settings = settings
        self._connection: Any = None
        self._lock = Lock()

    def _client(self) -> Any:
        with self._lock:
            if self._connection is None:
                self._connection = _connect(self._settings)
            return self._connection

    def execute(self, script: str, keys: list[str], arguments: list[str | int]) -> int:
        """Keep every operation in its deployment's Redis hash slot."""
        scope = self._settings.get("SCOPE", "")
        if not re.fullmatch(r"[-a-zA-Z0-9._]{1,128}", scope):
            raise AdmissionUnavailable("Redis scope is required")
        namespace = hashlib.sha256(scope.encode()).hexdigest()
        scoped = [f"penguin:{{{namespace}}}:v1:{key}" for key in keys]
        try:
            from redis.exceptions import RedisError
        except ImportError:
            raise AdmissionUnavailable("Redis support unavailable") from None
        try:
            value = self._client().eval(script, len(scoped), *scoped, *arguments)
        except (RedisError, OSError, ValueError, TypeError, ImportError, OverflowError):
            # Driver exceptions can include endpoint or authentication details.
            raise AdmissionUnavailable("Redis admission unavailable") from None
        if type(value) is not int:
            raise AdmissionUnavailable("Invalid Redis admission result")
        return value

    def close(self) -> None:
        """Release the admission connection pool during owner shutdown."""
        with self._lock:
            client, self._connection = self._connection, None
        if client is not None:
            client.close()


def configured_redis() -> RedisAdmission | None:
    """Use local storage only when the operator has supplied no Redis settings."""
    settings = {
        key.removeprefix(_PREFIX): value
        for key, value in os.environ.items()
        if key.startswith(_PREFIX)
    }
    return RedisAdmission(settings) if settings else None
