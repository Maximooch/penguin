"""Private, isolated browser-harness worker. Input and progress use JSON lines."""

from __future__ import annotations

import importlib
import json
import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["perform"]

_MAX_BYTES = 64 * 1024


def _page(helpers: Any) -> dict[str, Any]:
    """Return inspectable page metadata, never a page body or helper object."""
    info = helpers.page_info()
    if not isinstance(info, dict):
        return {}
    return {
        key: info[key]
        for key in ("url", "title", "viewport", "scroll", "page", "page_size")
        if key in info
    }


def perform(request: dict[str, Any], report: Callable[..., None]) -> dict[str, Any]:
    """Start the configured daemon or use it for one navigation."""
    if request["phase"] == "startup":
        admin = importlib.import_module("browser_harness.admin")
        env = request["environment"]
        admin.ensure_daemon(name=env["BU_NAME"], env=env)
        return {"ready": True}

    helpers = importlib.import_module("browser_harness.helpers")
    target = helpers.new_tab(request["url"])
    report(phase="snapshot", target_id=target)
    loaded = state = None
    timed_out = False
    if request["wait"]:
        # If wait_for_load blocks, provide what was already observable.
        try:
            report(phase="load", page_info=_page(helpers))
        except (AttributeError, OSError, RuntimeError, ValueError):
            report(phase="load")
        try:
            loaded = bool(helpers.wait_for_load(timeout=request["timeout"]))
        except TimeoutError:
            loaded = False
            timed_out = True
        if loaded:
            state = "complete"
        else:
            try:
                ready = helpers.js("document.readyState")
            except (AttributeError, OSError, RuntimeError, ValueError):
                ready = None
            if ready in ("loading", "interactive", "complete"):
                state = ready
            loaded = state == "complete" and not timed_out
            timed_out = not loaded
    report(phase="page_info", loaded=loaded, ready_state=state)
    try:
        info = _page(helpers)
    except (AttributeError, OSError, RuntimeError, ValueError):
        if not timed_out:
            raise
        info = {}
    return {"page_info": info, "load_timeout": timed_out}


def _main() -> None:
    # Keep helper logging and any spawned daemon out of the protocol stream.
    # The duplicated descriptor is non-inheritable by default.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as channel:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

        def send(**fields: Any) -> None:
            packet = json.dumps(fields, allow_nan=False).encode("ascii") + b"\n"
            if len(packet) > _MAX_BYTES:
                raise ValueError("Worker response exceeds the protocol limit")
            channel.write(packet)
            channel.flush()

        try:
            raw = sys.stdin.buffer.readline(_MAX_BYTES + 1)
            if not raw.endswith(b"\n") or len(raw) > _MAX_BYTES:
                raise ValueError("Invalid worker request")
            request = json.loads(raw)
            result = perform(request, send)
            send(done=True, **result)
        except ModuleNotFoundError:
            send(error="unavailable")
        except TimeoutError:
            send(error="timeout")
        except Exception:
            # Package exceptions can embed credentials, URLs or page contents.
            send(error="helper_failed")


if __name__ == "__main__":
    _main()
