"""Stable HTTP errors for unexpected failures in web domain services."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING

from fastapi import HTTPException

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["operation"]

logger = logging.getLogger(__name__)


@contextmanager
def operation(label: str) -> Iterator[None]:
    """Keep declared HTTP errors and redact private paths, answers and credentials."""
    try:
        yield
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("%s failed (%s)", label, type(exc).__name__)
        raise HTTPException(500, detail=f"{label} failed") from exc
