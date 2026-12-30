"""Authentication middleware and local session helpers for Penguin web API.

Supports API key and JWT authentication for external clients plus a
startup-token-to-cookie bootstrap flow for local browser sessions.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
from collections import OrderedDict
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from ipaddress import ip_address
from threading import Lock
from typing import TYPE_CHECKING, Any, Optional

import jwt
from fastapi import HTTPException, Request, WebSocket, WebSocketException, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.middleware.base import BaseHTTPMiddleware

from penguin.local_auth import is_web_auth_enabled
from penguin.security.approval_owner import (
    approval_owner,
    approval_owner_scope,
    credential_owner,
    isolated_approval_owner,
)
from penguin.security.credential_identity import local_identity_key
from penguin.system.session_paths import is_session_id
from penguin.web.middleware.web_limits import (
    RateLimited,
    WebLimits,
    credential_bucket,
    http_failure,
)
from penguin.web.services.web_admission import AdmissionUnavailable

if TYPE_CHECKING:
    from starlette.middleware.base import RequestResponseEndpoint
    from starlette.responses import Response

logger = logging.getLogger(__name__)

DEFAULT_SESSION_COOKIE_NAME = "penguin_session"
DEFAULT_SESSION_COOKIE_PATH = "/"
DEFAULT_SESSION_COOKIE_SAMESITE = "lax"
DEFAULT_SESSION_EXPIRATION_SECONDS = 12 * 60 * 60
STARTUP_TOKEN_ENV = "PENGUIN_AUTH_STARTUP_TOKEN"
SESSION_SECRET_ENV = "PENGUIN_SESSION_SECRET"
_EPHEMERAL_COOKIE_SECRET = secrets.token_urlsafe(32)
_AUTH_SECRET_LOCK = Lock()
_AUTH_WARNING_LOCK = Lock()
_AUTH_FAILURE_CACHE_LIMIT = 256
_DYNAMIC_PATH_SEGMENT = re.compile(
    r"^(?:[0-9]+|[0-9a-fA-F-]{8,}|session_[A-Za-z0-9_:-]+|msg_[A-Za-z0-9_:-]+|task_[A-Za-z0-9_:-]+)$"
)
_SEEN_AUTH_FAILURES: "OrderedDict[tuple[str, str], None]" = OrderedDict()
LINK_SERVICE_HTTP_SCOPE = frozenset(
    {
        ("GET", "/api/v1/link/capabilities"),
        ("POST", "/api/v1/specs/parse"),
        ("GET", "/api/v1/link/chat-request"),
        ("POST", "/api/v1/link/child-events"),
        ("POST", "/api/v1/link/chat-request/cancel"),
        ("POST", "/api/v1/link/chat-request/steer"),
        ("POST", "/api/v1/chat/message"),
    }
)
LINK_SERVICE_FORBIDDEN_DETAIL = (
    "The Link execution credential is not authorized for this endpoint."
)


def _link_service_allowed(method: str, path: str) -> bool:
    """Allow only exact Link method/path pairs and one safe session ID."""
    if (method, path) in LINK_SERVICE_HTTP_SCOPE:
        return True
    prefix = "/api/v1/link/session/"
    if not path.startswith(prefix):
        return False
    session_id, _, operation = path[len(prefix):].partition("/")
    return is_session_id(session_id) and (method, operation) in {
        ("GET", "export"),
        ("PUT", "import"),
    }


# Security scheme for Bearer token
security = HTTPBearer(auto_error=False)


class AuthenticationError(Exception):
    """Raised when authentication fails."""

    pass


class AuthConfig:
    """Authentication configuration."""

    def __init__(self):
        self.limits = WebLimits()
        self.reload_from_env()

    def reload_from_env(self) -> None:
        """Reload auth keys and settings from the current process environment."""
        # API Key authentication
        self.api_keys = self._load_api_keys()

        # JWT authentication
        self.jwt_secret = os.getenv("PENGUIN_JWT_SECRET")
        self.jwt_algorithm = os.getenv("PENGUIN_JWT_ALGORITHM", "HS256")
        self.jwt_expiration_hours = int(os.getenv("PENGUIN_JWT_EXPIRATION_HOURS", "24"))

        # Link-specific configuration
        self.link_api_key = os.getenv("LINK_API_KEY", "").strip() or None
        if self.link_api_key and self.link_api_key in self.api_keys:
            raise ValueError(
                "LINK_API_KEY must not also appear in PENGUIN_API_KEYS; "
                "configure distinct credentials."
            )
        self.link_auth_required = (
            os.getenv("PENGUIN_LINK_AUTH_REQUIRED", "false").lower() == "true"
        )
        self.a2a_api_key = os.getenv("PENGUIN_A2A_API_KEY", "").strip() or None
        if self.a2a_api_key and (
            self.a2a_api_key in self.api_keys or self.a2a_api_key == self.link_api_key
        ):
            raise ValueError("PENGUIN_A2A_API_KEY must be distinct from other API keys.")

        # General auth settings
        self.auth_enabled = is_web_auth_enabled()
        self.public_endpoints = self._load_public_endpoints()
        self.session_cookie_name = os.getenv(
            "PENGUIN_SESSION_COOKIE_NAME", DEFAULT_SESSION_COOKIE_NAME
        )
        self.session_cookie_path = os.getenv(
            "PENGUIN_SESSION_COOKIE_PATH", DEFAULT_SESSION_COOKIE_PATH
        )
        self.session_cookie_samesite = _normalize_samesite(
            os.getenv(
                "PENGUIN_SESSION_COOKIE_SAMESITE", DEFAULT_SESSION_COOKIE_SAMESITE
            )
        )
        self.session_expiration_seconds = int(
            os.getenv(
                "PENGUIN_SESSION_EXPIRATION_SECONDS",
                str(DEFAULT_SESSION_EXPIRATION_SECONDS),
            )
        )

    def _load_api_keys(self) -> set:
        """Load valid API keys from environment."""
        keys = set()

        # Load from PENGUIN_API_KEYS (comma-separated)
        api_keys_str = os.getenv("PENGUIN_API_KEYS", "")
        if api_keys_str:
            keys.update(k.strip() for k in api_keys_str.split(",") if k.strip())

        return keys

    def _load_public_endpoints(self) -> set:
        """Load endpoints that don't require authentication."""
        public = {
            "/",
            "/authorize",
            "/chat",
            "/dashboard",
            "/openapi.json",
            "/api/docs",
            "/api/redoc",
            "/api/openapi.json",
            "/api/v1/health",
            "/api/v1/auth/session",
            "/api/v1/auth/logout",
            "/.well-known/agent-card.json",
            "/favicon.ico",
            "/apple-touch-icon.png",
            "/apple-touch-icon-precomposed.png",
            "/static/",
        }

        # Load additional public endpoints from environment
        public_str = os.getenv("PENGUIN_PUBLIC_ENDPOINTS", "")
        if public_str:
            public.update(p.strip() for p in public_str.split(",") if p.strip())

        return public

    @property
    def public_endpoint_prefixes(self) -> set[str]:
        """Return public endpoints that should be treated as prefixes."""
        return {
            path for path in self.public_endpoints if path.endswith("/") and path != "/"
        }

    @property
    def public_endpoint_exact_matches(self) -> set[str]:
        """Return public endpoints that require exact path matches."""
        return self.public_endpoints - self.public_endpoint_prefixes

    def is_public_endpoint(self, path: str) -> bool:
        """Check if an endpoint is public (doesn't require auth)."""
        if path in self.public_endpoint_exact_matches:
            return True

        return any(path.startswith(prefix) for prefix in self.public_endpoint_prefixes)

    @property
    def requires_startup_token(self) -> bool:
        """Return whether local bootstrap token auth should be enabled."""
        return self.auth_enabled and not self.api_keys


# Public-endpoint matching convention:
# - entries ending with "/" (except "/" itself) are treated as prefix matches
# - all other entries require exact path equality
# `is_public_endpoint()` checks exact matches first, then falls back to prefix matching.


def _normalize_samesite(value: str) -> str:
    """Return a valid cookie SameSite value."""
    normalized = (value or "").strip().lower()
    if normalized in {"lax", "strict", "none"}:
        return normalized
    return DEFAULT_SESSION_COOKIE_SAMESITE


def _is_loopback_host(host: str) -> bool:
    """Return whether the provided host resolves to loopback."""
    normalized = (host or "").strip().lower()
    if normalized in {"127.0.0.1", "localhost", "::1"}:
        return True
    try:
        return ip_address(normalized).is_loopback
    except ValueError:
        return False


def _connection_host(connection: Any) -> str | None:
    """Return the peer host for an HTTP or WebSocket connection."""
    client = getattr(connection, "client", None)
    if client is None:
        return None
    if isinstance(client, (tuple, list)):
        return str(client[0]) if client else None
    host = getattr(client, "host", None)
    return str(host) if host else None


def _is_loopback_peer(connection: Any) -> bool:
    """Return whether the peer connected from a loopback address."""
    host = _connection_host(connection)
    return _is_loopback_host(host or "") if host else False


def _normalize_auth_failure_path(path: str) -> str:
    """Bucket dynamic paths so auth-failure suppression stays bounded."""
    normalized = (path or "/").split("?", 1)[0].strip() or "/"
    if normalized == "/":
        return normalized

    parts = [
        ":id" if _DYNAMIC_PATH_SEGMENT.match(part) else part
        for part in normalized.split("/")
        if part
    ]
    return "/" + "/".join(parts)


def _load_or_create_secret(env_name: str, *, bytes_length: int) -> str:
    """Load an auth secret from env or create one for this process tree."""
    value = os.getenv(env_name, "").strip()
    if value:
        return value

    with _AUTH_SECRET_LOCK:
        value = os.getenv(env_name, "").strip()
        if value:
            return value

        generated = secrets.token_urlsafe(bytes_length)
        os.environ[env_name] = generated
        return generated


def get_startup_auth_token(config: Optional[AuthConfig] = None) -> Optional[str]:
    """Return the loopback bootstrap token when auth needs local browser bootstrap."""
    auth_config = config or AuthConfig()
    if not auth_config.requires_startup_token:
        return None
    return _load_or_create_secret(STARTUP_TOKEN_ENV, bytes_length=24)


def get_session_secret(config: Optional[AuthConfig] = None) -> str:
    """Return the signing secret used for Penguin browser session cookies."""
    auth_config = config or AuthConfig()
    explicit_secret = os.getenv(SESSION_SECRET_ENV, "").strip()
    if explicit_secret:
        return explicit_secret
    if auth_config.jwt_secret:
        return auth_config.jwt_secret
    return _EPHEMERAL_COOKIE_SECRET


def _browser_owner(method: str, credential: str, config: AuthConfig) -> str:
    """Proof of the source credential, valid across a restart with stable secrets."""
    configured = os.getenv(SESSION_SECRET_ENV, "").strip() or config.jwt_secret
    try:
        key = configured.encode() if configured else local_identity_key()
    except (ValueError, OSError) as exc:
        raise AuthenticationError("Credential identity storage unavailable") from exc
    return credential_owner(method, credential, key=key)


def authenticate_local_session_token(
    token: str,
    config: Optional[AuthConfig] = None,
    connection: Any = None,
) -> dict:
    """Authenticate a token exchanged for a local browser session."""
    auth_config = config or AuthConfig()
    candidate = (token or "").strip()
    if not candidate:
        raise AuthenticationError("Local authorization token is required")

    startup_token = get_startup_auth_token(auth_config)
    if startup_token and secrets.compare_digest(candidate, startup_token):
        if not _is_loopback_peer(connection):
            raise AuthenticationError(
                "Local startup token is only valid from loopback clients"
            )
        return {
            "method": "startup_token",
            "subject": "local_bootstrap",
            "metadata": {
                "interactive": True,
                "approval_owner": _browser_owner(
                    "startup_token", candidate, auth_config
                ),
            },
        }

    if validate_api_key(candidate, auth_config):
        return {
            "method": "api_key",
            "subject": "api_client",
            "metadata": {
                "approval_owner": _browser_owner("api_key", candidate, auth_config),
            },
        }

    raise AuthenticationError("Invalid local authorization token")


def create_session_token(
    subject: str,
    *,
    auth_method: str,
    config: Optional[AuthConfig] = None,
    metadata: Optional[dict] = None,
) -> str:
    """Create a signed browser session token for Penguin local auth."""
    auth_config = config or AuthConfig()
    issued_at = datetime.utcnow()
    claims = {
        "sub": subject,
        "type": "session",
        "auth_method": auth_method,
        "iat": issued_at,
        "exp": issued_at + timedelta(seconds=auth_config.session_expiration_seconds),
    }
    if metadata:
        claims["metadata"] = metadata

    return jwt.encode(
        claims,
        get_session_secret(auth_config),
        algorithm=auth_config.jwt_algorithm,
    )


def validate_session_token(token: str, config: Optional[AuthConfig] = None) -> dict:
    """Validate a signed Penguin browser session token."""
    auth_config = config or AuthConfig()
    try:
        claims = jwt.decode(
            token,
            get_session_secret(auth_config),
            algorithms=[auth_config.jwt_algorithm],
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("Session has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError(f"Invalid session token: {exc}") from exc

    if claims.get("type") != "session":
        raise AuthenticationError("Invalid session token type")
    # A cookie minted from a revoked credential must not remain an independent
    # way to approve its requests. Legacy cookies only carried a key prefix.
    method = claims.get("auth_method")
    metadata = claims.get("metadata")
    owner = metadata.get("approval_owner") if isinstance(metadata, dict) else None
    require_local_owner(method, owner, auth_config)
    return claims


def require_local_owner(
    method: str | None, owner: str | None, auth_config: AuthConfig
) -> None:
    """Reject a grant whose original local credential has been revoked."""
    if method == "api_key":
        sources = auth_config.api_keys
    elif method == "startup_token":
        sources = {get_startup_auth_token(auth_config)}
    else:
        sources = set()
    if not isinstance(owner, str) or not re.fullmatch(r"[a-f0-9]{64}", owner):
        raise AuthenticationError("Local authorization changed. Sign in again.")
    if not any(
        credential
        and secrets.compare_digest(
            owner, _browser_owner(method, credential, auth_config)
        )
        for credential in sources
    ):
        raise AuthenticationError("Local authorization changed. Sign in again.")


def build_session_cookie_settings(
    request: Request,
    config: Optional[AuthConfig] = None,
) -> dict[str, Any]:
    """Build safe cookie settings for Penguin local browser sessions."""
    auth_config = config or AuthConfig()
    host = (_connection_host(request) or "").strip().lower()
    secure = request.url.scheme == "https"
    if not secure and not _is_loopback_host(host):
        raise AuthenticationError(
            "Browser session cookies are only issued for loopback hosts or HTTPS origins"
        )

    return {
        "expires": auth_config.session_expiration_seconds,
        "httponly": True,
        "max_age": auth_config.session_expiration_seconds,
        "path": auth_config.session_cookie_path,
        "samesite": auth_config.session_cookie_samesite,
        "secure": secure,
    }


def build_auth_remediation(config: Optional[AuthConfig] = None) -> str:
    """Return a concise remediation message for unauthorized local requests."""
    auth_config = config or AuthConfig()
    if auth_config.requires_startup_token:
        return (
            "Use the startup token in an X-API-Key header or authenticate via "
            "POST /api/v1/auth/session, or "
            "restart local-only without auth using PENGUIN_AUTH_ENABLED=false uv run penguin-web."
        )

    return (
        "Provide an X-API-Key or Authorization header, or create a local session at "
        "POST /api/v1/auth/session."
    )


def build_unauthorized_message(config: Optional[AuthConfig] = None) -> str:
    """Return the user-facing unauthorized message for protected Penguin routes."""
    return f"This Penguin instance is protected. {build_auth_remediation(config)}"


def log_auth_failure_once(
    transport: str, path: str, config: Optional[AuthConfig] = None
) -> None:
    """Warn once per transport/path pair to avoid repeated auth log spam."""
    key = (transport, _normalize_auth_failure_path(path))
    with _AUTH_WARNING_LOCK:
        first_failure = key not in _SEEN_AUTH_FAILURES
        if first_failure:
            _SEEN_AUTH_FAILURES[key] = None
            while len(_SEEN_AUTH_FAILURES) > _AUTH_FAILURE_CACHE_LIMIT:
                _SEEN_AUTH_FAILURES.popitem(last=False)

    if first_failure:
        logger.warning(
            "Unauthorized %s request to %s. %s",
            transport,
            path,
            build_auth_remediation(config),
        )
    else:
        logger.debug("Unauthorized %s request to %s", transport, path)


def extract_api_key(connection: Any) -> Optional[str]:
    """Extract API key from request or websocket headers."""
    headers = connection.headers

    api_key = headers.get("X-API-Key")
    if api_key:
        return api_key

    link_key = headers.get("X-Link-API-Key")
    if link_key:
        return link_key

    return None


def extract_bearer_token(connection: Any) -> Optional[str]:
    """Extract Bearer token from Authorization header."""
    auth_header = connection.headers.get("Authorization")
    if not auth_header:
        return None

    parts = auth_header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None

    return parts[1]


def extract_session_cookie(
    connection: Any,
    config: Optional[AuthConfig] = None,
) -> Optional[str]:
    """Extract the Penguin session cookie from an HTTP or WebSocket connection."""
    auth_config = config or AuthConfig()

    cookies = getattr(connection, "cookies", None)
    if cookies is not None:
        try:
            session_cookie = cookies.get(auth_config.session_cookie_name)
        except Exception:
            session_cookie = None
        if session_cookie:
            return session_cookie

    cookie_header = connection.headers.get("cookie") or connection.headers.get("Cookie")
    if not cookie_header:
        return None

    parsed = SimpleCookie()
    parsed.load(cookie_header)
    morsel = parsed.get(auth_config.session_cookie_name)
    if morsel is None:
        return None
    return morsel.value


def validate_api_key(api_key: str, config: AuthConfig) -> bool:
    """Validate an API key against configured keys."""
    if not api_key:
        return False
    return any(secrets.compare_digest(api_key, key) for key in config.api_keys)


def authenticate_link_service_request(
    request: Request,
    config: Optional[AuthConfig] = None,
) -> dict[str, Any]:
    """Authenticate a request as Link's dedicated internal service identity."""

    auth_config = config or AuthConfig()
    expected = str(auth_config.link_api_key or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Link service authentication is not configured in Penguin.",
        )

    candidate = extract_api_key(request) or extract_bearer_token(request) or ""
    if not secrets.compare_digest(candidate, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Link execution requires the dedicated Link service credential.",
        )

    return {
        "method": "link_service",
        "subject": "link",
        "metadata": {"service": "link"},
    }


def validate_startup_token(
    token: str, config: AuthConfig, connection: Any = None
) -> bool:
    """Validate the process-local startup token for local non-browser clients."""
    if not config.requires_startup_token or not token:
        return False
    if not _is_loopback_peer(connection):
        return False

    startup_token = get_startup_auth_token(config)
    if not startup_token:
        return False

    return secrets.compare_digest(token, startup_token)


def validate_jwt(token: str, config: AuthConfig) -> dict:
    """Validate and decode a JWT token using the provided config."""
    if not config.jwt_secret:
        raise AuthenticationError("JWT authentication not configured")

    try:
        claims = jwt.decode(token, config.jwt_secret, algorithms=[config.jwt_algorithm])
        if claims.get("type") == "session":
            raise AuthenticationError("A browser cookie cannot be used as a bearer")

        if "exp" in claims:
            exp_timestamp = claims["exp"]
            if datetime.utcfromtimestamp(exp_timestamp) < datetime.utcnow():
                raise AuthenticationError("Token has expired")

        return claims

    except jwt.ExpiredSignatureError:
        raise AuthenticationError("Token has expired")
    except jwt.InvalidTokenError as e:
        raise AuthenticationError(f"Invalid token: {str(e)}")


def connection_approval_owner(
    connection: Any, auth: dict[str, Any] | None, config: AuthConfig | None = None
) -> str | None:
    """Bind grants to the credential actually selected by authentication.

    A verified browser cookie inherits the API key or startup token exchanged
    for it. Bearer tokens use their own credential identity. No session ID or
    tool-provided context participates in authentication.
    """
    if not auth or auth.get("method") == "anonymous":
        return None
    method = auth["method"]
    if method == "session":
        return auth["metadata"]["metadata"]["approval_owner"]
    if method in {"api_key", "startup_token"}:
        return _browser_owner(
            method, extract_api_key(connection) or "", config or AuthConfig()
        )
    if method == "jwt":
        return _browser_owner(
            method, extract_bearer_token(connection) or "", config or AuthConfig()
        )
    # A service credential can represent multiple execution owners.
    return secrets.token_hex(32)


def websocket_approval_owner(
    websocket: WebSocket, auth: dict[str, Any] | None
) -> str | None:
    """Close a chat handshake if the verified identity cannot be loaded."""
    ticket_owner = getattr(getattr(websocket, "state", None), "ws_ticket_owner", None)
    if isinstance(ticket_owner, str):
        return ticket_owner
    try:
        return connection_approval_owner(websocket, auth)
    except AuthenticationError as exc:
        raise WebSocketException(
            code=status.WS_1013_TRY_AGAIN_LATER,
            reason="Credential identity unavailable",
        ) from exc


class AuthenticationMiddleware(BaseHTTPMiddleware):
    """Middleware for authenticating API requests."""

    def __init__(self, app, config: Optional[AuthConfig] = None):
        super().__init__(app)
        self.config = config or AuthConfig()

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Process request and validate authentication."""
        limits = self.config.limits

        async def admitted(current: Request) -> Response:
            if limits.enabled:
                principal = credential_bucket(
                    getattr(current.state, "auth_method", None),
                    approval_owner(),
                    getattr(current.state, "auth_metadata", {}),
                    self.config.jwt_secret,
                )
                await limits.admit(current, principal)
            response = await call_next(current)
            if (
                current.method == "POST"
                and current.url.path == "/api/v1/auth/session"
                and response.status_code == 401
            ):
                await limits.failed(current)
            return response

        try:
            return await self._authenticated(request, admitted)
        except (RateLimited, AdmissionUnavailable) as exc:
            return http_failure(exc)

    async def _authenticated(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if request.url.path.startswith("/a2a/"):
            authorization = request.headers.get("authorization", "")
            token = authorization[7:] if authorization.startswith("Bearer ") else ""
            if not self.config.a2a_api_key or not secrets.compare_digest(
                token, self.config.a2a_api_key
            ):
                await self.config.limits.failed(request)
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "A2A bearer credential required."},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            request.state.authenticated = True
            request.state.auth_method = "a2a_service"
            request.state.auth_subject = "a2a_client"
            with isolated_approval_owner():
                return await call_next(request)
        # Skip auth if disabled
        if not self.config.auth_enabled:
            return await call_next(request)

        # Skip auth for public endpoints
        if self.config.is_public_endpoint(request.url.path):
            return await call_next(request)

        try:
            auth_result = await self._authenticate_request(request)
        except AuthenticationError:
            await self.config.limits.failed(request)
            log_auth_failure_once("http", request.url.path, self.config)
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={
                    "detail": {
                        "error": {
                            "code": "AUTHENTICATION_FAILED",
                            "message": build_unauthorized_message(self.config),
                            "recoverable": False,
                            "suggested_action": build_auth_remediation(self.config),
                        }
                    }
                },
                headers={"WWW-Authenticate": "Bearer"},
            )
        except Exception:
            logger.exception("Unexpected error in authentication")
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={
                    "detail": {
                        "error": {
                            "code": "AUTHENTICATION_ERROR",
                            "message": "Internal authentication error",
                            "recoverable": True,
                            "suggested_action": "retry",
                        }
                    }
                },
            )

        if (
            auth_result["method"] == "link_service"
            and not _link_service_allowed(request.method.upper(), request.url.path)
        ):
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": LINK_SERVICE_FORBIDDEN_DETAIL},
            )

        # Add auth info to request state
        request.state.authenticated = True
        request.state.auth_method = auth_result["method"]
        request.state.auth_subject = auth_result.get("subject", "unknown")
        request.state.auth_metadata = auth_result.get("metadata", {})

        try:
            owner = connection_approval_owner(request, auth_result, self.config)
        except AuthenticationError:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "Credential identity unavailable"},
            )
        from penguin.tools.providers.mcp_service import mcp_web_scope

        with approval_owner_scope(owner), mcp_web_scope(auth_result["method"]):
            return await call_next(request)

    async def _authenticate_request(self, request: Request) -> dict:
        """Authenticate a request using available methods."""
        return authenticate_connection(request, self.config)

    def create_jwt(self, subject: str, metadata: Optional[dict] = None) -> str:
        """Create a JWT token for a subject.

        Args:
            subject: Subject identifier (user ID, service name, etc.)
            metadata: Additional claims to include in the token

        Returns:
            Encoded JWT token
        """
        if not self.config.jwt_secret:
            raise ValueError("JWT secret not configured")

        # Build claims
        claims = {
            "sub": subject,
            "iat": datetime.utcnow(),
            "exp": datetime.utcnow()
            + timedelta(hours=self.config.jwt_expiration_hours),
        }

        # Add metadata
        if metadata:
            claims.update(metadata)

        # Encode token
        token = jwt.encode(
            claims, self.config.jwt_secret, algorithm=self.config.jwt_algorithm
        )

        return token


# Dependency for route-level auth
async def require_auth(
    request: Request, credentials: Optional[HTTPAuthorizationCredentials] = None
) -> dict:
    """FastAPI dependency for requiring authentication.

    Usage:
        @router.get("/protected")
        async def protected_endpoint(auth: dict = Depends(require_auth)):
            return {"user": auth["subject"]}
    """
    if not hasattr(request.state, "authenticated") or not request.state.authenticated:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": {
                    "code": "AUTHENTICATION_REQUIRED",
                    "message": "Authentication required for this endpoint",
                    "recoverable": False,
                    "suggested_action": "provide_credentials",
                }
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {
        "method": request.state.auth_method,
        "subject": request.state.auth_subject,
        "metadata": request.state.auth_metadata,
    }


def authenticate_connection(
    connection: Any,
    config: Optional[AuthConfig] = None,
) -> dict:
    """Authenticate an HTTP or WebSocket connection using shared auth rules."""
    auth_config = config or AuthConfig()

    api_key = extract_api_key(connection)
    if api_key:
        if auth_config.link_api_key and secrets.compare_digest(
            api_key,
            auth_config.link_api_key,
        ):
            return {
                "method": "link_service",
                "subject": "link",
                "metadata": {"service": "link"},
            }
        if validate_api_key(api_key, auth_config):
            return {
                "method": "api_key",
                "subject": "api_client",
                "metadata": {},
            }

        if validate_startup_token(api_key, auth_config, connection):
            return {
                "method": "startup_token",
                "subject": "local_bootstrap",
                "metadata": {"interactive": False},
            }

    token = extract_bearer_token(connection)
    if token:
        claims = validate_jwt(token, auth_config)
        return {
            "method": "jwt",
            "subject": claims.get("sub", "unknown"),
            "metadata": claims,
        }

    session_token = extract_session_cookie(connection, auth_config)
    if session_token:
        claims = validate_session_token(session_token, auth_config)
        return {
            "method": "session",
            "subject": claims.get("sub", "unknown"),
            "metadata": claims,
        }

    raise AuthenticationError("No valid authentication credentials provided")


async def require_websocket_auth(
    websocket: WebSocket,
    config: Optional[AuthConfig] = None,
) -> dict:
    """Authenticate a WebSocket connection before accept()."""
    from penguin.web.middleware.ws_ticket import check_ticket_handshake

    app = getattr(websocket, "scope", {}).get("app")
    auth_config = (
        config
        or getattr(getattr(app, "state", None), "auth_config", None)
        or AuthConfig()
    )
    try:
        ticket = await check_ticket_handshake(websocket, auth_config)
        if ticket is not None:
            auth_result = ticket
        elif not auth_config.auth_enabled or auth_config.is_public_endpoint(
            websocket.url.path
        ):
            auth_result = {"method": "anonymous", "subject": "public", "metadata": {}}
        else:
            auth_result = authenticate_connection(websocket, auth_config)
    except AdmissionUnavailable as exc:
        raise WebSocketException(
            code=status.WS_1013_TRY_AGAIN_LATER,
            reason="WebSocket admission temporarily unavailable",
        ) from exc
    except AuthenticationError as exc:
        try:
            await auth_config.limits.failed(websocket)
        except (RateLimited, AdmissionUnavailable) as failure:
            raise WebSocketException(
                code=status.WS_1013_TRY_AGAIN_LATER,
                reason="WebSocket admission temporarily unavailable",
            ) from failure
        log_auth_failure_once("websocket", websocket.url.path, auth_config)
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason=build_unauthorized_message(auth_config),
        ) from exc

    if auth_result["method"] == "link_service":
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason=LINK_SERVICE_FORBIDDEN_DETAIL,
        )

    if auth_config.limits.enabled:
        try:
            principal = getattr(websocket.state, "ws_quota_principal", None)
            if principal is None:
                principal = credential_bucket(
                    auth_result["method"],
                    connection_approval_owner(websocket, auth_result, auth_config),
                    auth_result.get("metadata", {}),
                    auth_config.jwt_secret,
                )
            buckets = await auth_config.limits.admit(websocket, principal)
            if websocket.url.path == "/api/v1/chat/stream":
                websocket.state.chat_admission = (auth_config.limits, buckets, True)
        except (AuthenticationError, RateLimited, AdmissionUnavailable) as failure:
            raise WebSocketException(
                code=status.WS_1013_TRY_AGAIN_LATER,
                reason="WebSocket admission temporarily unavailable",
            ) from failure
    if auth_result["method"] == "anonymous":
        return auth_result
    websocket.state.authenticated = True
    websocket.state.auth_method = auth_result["method"]
    websocket.state.auth_subject = auth_result.get("subject", "unknown")
    websocket.state.auth_metadata = auth_result.get("metadata", {})
    return auth_result


async def accept_websocket(websocket: WebSocket) -> None:
    """Never reflect the secret portion of a ticket offer to the peer."""
    from penguin.web.middleware.ws_ticket import PROTOCOL

    if getattr(getattr(websocket, "state", None), "ws_ticket_verified", False) is True:
        await websocket.accept(subprotocol=PROTOCOL)
    else:
        await websocket.accept()
