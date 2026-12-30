"""In-memory harness loaded only by the isolated browser worker tests."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any


def main() -> None:
    """Run the production transport with fake helpers and no network calls."""
    worker, behavior, folder = sys.argv[1:]
    parent = Path(folder)
    admin = types.ModuleType("browser_harness.admin")
    helpers = types.ModuleType("browser_harness.helpers")
    name = os.environ["BU_NAME"]

    def record(event: str, **fields: Any) -> None:
        with (parent / "events").open("a", encoding="utf-8") as output:
            print(
                json.dumps(
                    {
                        "event": event,
                        "pid": os.getpid(),
                        "name": name,
                        "isolated": bool(sys.flags.isolated)
                        and folder not in sys.path
                        and "PYTHONPATH" not in os.environ,
                        "clean": "SYNTHETIC_TOKEN" not in os.environ,
                        "private": not any("private.test" in item for item in sys.argv),
                        **fields,
                    }
                ),
                file=output,
            )

    def block(phase: str) -> None:
        if behavior != f"hang_{phase}":
            return
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        record("blocked", child=child.pid)
        time.sleep(30)

    def ensure_daemon(**kwargs: Any) -> None:
        assert kwargs["name"] == name == kwargs["env"]["BU_NAME"]
        record("startup")
        block("startup")
        if behavior == "daemon":
            keeper = """import pathlib, sys, time
root = pathlib.Path(sys.argv[1])
deadline = time.monotonic() + 8
while time.monotonic() < deadline and not (root / 'release').exists():
    (root / 'alive').touch()
    time.sleep(0.02)
"""
            daemon = subprocess.Popen(
                [sys.executable, "-I", "-c", keeper, folder],
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            record("daemon", child=daemon.pid)

    def new_tab(url: str) -> str:
        assert url.startswith("https://private.test/")
        record("new_tab")
        block("new_tab")
        return "target-example"

    def wait_for_load(timeout: float) -> bool:
        record("wait", timeout=timeout)
        block("load")
        if behavior == "load_timeout":
            raise TimeoutError("private.test belongs only in the fixture")
        return behavior not in {"loading", "ready"}

    def page_info() -> dict[str, Any]:
        record("page_info")
        block("page_info")
        return {
            "url": f"https://{name}.example.test/",
            "title": "Example",
            "viewport": {"width": 1200, "height": 800},
            "body": "unrelated page text" * 10000,
        }

    if behavior == "flood":
        sys.stdout.write("x" * 70000)
        return
    admin.ensure_daemon = ensure_daemon
    helpers.new_tab = new_tab
    helpers.page_info = page_info
    helpers.wait_for_load = wait_for_load
    helpers.js = lambda expr: "complete" if behavior == "ready" else "loading"
    sys.modules["browser_harness.admin"] = admin
    sys.modules["browser_harness.helpers"] = helpers
    runpy.run_path(worker, run_name="__main__")


if __name__ == "__main__":
    main()
