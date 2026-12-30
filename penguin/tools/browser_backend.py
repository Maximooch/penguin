"""Select and describe installed browser backends without importing either."""

from __future__ import annotations

import importlib.util
import logging
import sys
from dataclasses import dataclass
from functools import lru_cache

__all__ = [
    "HARNESS_INSTALL",
    "HARNESS_UNSUPPORTED",
    "BrowserSelection",
    "select_browser",
    "supports_harness",
]

logger = logging.getLogger(__name__)
HARNESS_INSTALL = (
    "browser-harness is not installed. Install it from a trusted local checkout "
    "into Penguin's Python environment. It is not published on PyPI."
)
HARNESS_UNSUPPORTED = "browser-harness needs Python 3.11 or newer."
_PYDOLL_INSTALL = "Install penguin-ai[browser] to use the separate PyDoll tools."


def supports_harness() -> bool:
    """Keep the optional Python 3.11+ dependency out of Python 3.10."""
    return sys.version_info >= (3, 11)


def _package_path(name: str) -> str | None:
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError, OSError):
        return None
    if spec is None:
        return None
    if spec.submodule_search_locations:
        return str(next(iter(spec.submodule_search_locations)))
    return str(spec.origin) if spec.origin else None


@lru_cache(maxsize=1)
def _warn_missing(hint: str) -> None:
    logger.warning("Browser setup. %s", hint)


@dataclass(frozen=True)
class BrowserSelection:
    """Local detection details with a separate projection safe for the web."""

    configured: str
    selected: str
    reason: str
    hint: str
    harness_path: str | None
    pydoll_path: str | None

    def public(self) -> dict[str, str | bool]:
        """Exclude package paths and other private machine information."""
        return {
            "configured_backend": self.configured,
            "selected_backend": self.selected,
            "selected_backend_importable": self.selected
            in {"browser-harness", "pydoll"},
            "reason": self.reason,
            "hint": self.hint,
            "harness_available": bool(self.harness_path),
            "pydoll_available": bool(self.pydoll_path),
        }


def select_browser(
    backend: str = "auto", *, harness_enabled: bool = True, warn: bool = False
) -> BrowserSelection:
    """Choose a backend for setup guidance, never reroute a browser action."""
    if backend not in {"harness", "auto", "pydoll"}:
        return BrowserSelection(
            backend,
            "disabled",
            "disabled",
            "Browser tools are disabled in user settings.",
            None,
            None,
        )
    allowed = backend != "pydoll" and harness_enabled
    supported = supports_harness()
    harness = _package_path("browser_harness") if allowed and supported else None
    pydoll = _package_path("pydoll") if backend != "harness" else None
    if harness:
        return BrowserSelection(
            backend,
            "browser-harness",
            "ready",
            "Use browser_status to check the Chrome connection.",
            harness,
            pydoll,
        )
    if backend == "pydoll":
        reason = "ready" if pydoll else "pydoll_missing"
        hint = "Use pydoll_browser_* tools." if pydoll else _PYDOLL_INSTALL
    else:
        if not allowed:
            reason, hint = (
                "harness_disabled",
                "Chrome attachment is disabled in user settings.",
            )
        elif not supported:
            reason, hint = "unsupported_python", HARNESS_UNSUPPORTED
        else:
            reason, hint = "harness_missing", HARNESS_INSTALL
        if backend == "auto":
            hint += (
                " Use pydoll_browser_* tools for PyDoll."
                if pydoll
                else " " + _PYDOLL_INSTALL
            )
        if warn and reason == "harness_missing":
            _warn_missing(hint)
    return BrowserSelection(
        backend, "pydoll" if pydoll else "unavailable", reason, hint, harness, pydoll
    )
