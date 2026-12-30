"""Bound JSON bodies before FastAPI materializes them."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, NoReturn

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from .auth import require_auth

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

    from starlette.responses import Response

__all__ = ["AuthenticatedJSONRoute", "BoundedJSONRoute"]


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return values


def _invalid_constant(_: str) -> NoReturn:
    raise ValueError("Nonfinite JSON constant")


class _Request(Request):
    """Apply the limit to raw bytes, including requests with no Content-Length."""

    def __init__(self, request: Request, limit: int) -> None:
        super().__init__(request.scope, request.receive)
        self.limit = limit

    async def stream(self) -> AsyncIterator[bytes]:
        read = 0
        async for chunk in super().stream():
            read += len(chunk)
            if read > self.limit:
                raise HTTPException(413, "Request body too large")
            yield chunk

    async def json(self) -> Any:
        """Accept one UTF-8 JSON document without silently replacing a field."""
        try:
            return json.loads(
                (await self.body()).decode("utf-8"),
                object_pairs_hook=_object,
                parse_constant=_invalid_constant,
            )
        except (ValueError, RecursionError) as exc:
            raise HTTPException(400, "Invalid JSON request") from exc


class BoundedJSONRoute(APIRoute):
    """Reject oversize or ambiguous JSON before validating a typed body."""

    max_body_bytes = 4096
    require_authenticated = False

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def limited(request: Request) -> Response:
            if self.require_authenticated:
                await require_auth(request)
            headers = request.headers
            types = headers.getlist("content-type")
            if (
                len(types) != 1
                or types[0].partition(";")[0].strip().lower() != "application/json"
                or headers.get("content-encoding", "identity").strip().lower()
                != "identity"
                or len(headers.getlist("content-encoding")) > 1
            ):
                raise HTTPException(415, "Expected an uncompressed JSON request")
            lengths = headers.getlist("content-length")
            if lengths:
                length = lengths[0]
                if (
                    len(lengths) != 1
                    or "transfer-encoding" in headers
                    or not length.isascii()
                    or not length.isdecimal()
                ):
                    raise HTTPException(400, "Invalid Content-Length")
                digits = length.lstrip("0") or "0"
                cap = str(self.max_body_bytes)
                if (len(digits), digits) > (len(cap), cap):
                    raise HTTPException(413, "Request body too large")
            try:
                return await handler(_Request(request, self.max_body_bytes))
            except RequestValidationError as exc:
                # Validation details may include a credential or private document.
                raise HTTPException(422, "Invalid request fields") from exc

        return limited


class AuthenticatedJSONRoute(BoundedJSONRoute):
    """Require a verified caller before reading a JSON request."""

    require_authenticated = True
