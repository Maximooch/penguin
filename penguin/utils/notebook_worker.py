"""Private local IPython child. Only bounded JSON text crosses back to Penguin."""

from __future__ import annotations

import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import BinaryIO

__all__: list[str] = []

MAX_CELL_BYTES = 1024 * 1024
MAX_OUTPUT_CHARS = 128 * 1024
MAX_FRAME_BYTES = 6 * MAX_OUTPUT_CHARS + 1024


class _Capture(io.StringIO):
    """Keep oversized display output from filling the control pipe."""

    truncated = False

    def write(self, text: str) -> int:
        available = max(0, MAX_OUTPUT_CHARS - self.tell())
        super().write(text[:available])
        self.truncated |= len(text) > available
        return len(text)


def _cell(shell: Any, code: str, directory: str) -> str:
    os.chdir(directory)
    out, err = _Capture(), _Capture()
    with redirect_stdout(out), redirect_stderr(err):
        result = shell.run_cell(code, store_history=False)
    if result.success:
        parts = [out.getvalue().strip()]
        if result.result is not None and not parts[0]:
            parts.append(str(result.result))
        if err.getvalue().strip():
            parts.append("Warnings:\n" + err.getvalue().strip())
        value = (
            "\n".join(part for part in parts if part) or "Code executed successfully"
        )
    else:
        error = result.error_before_exec or result.error_in_exec
        value = f"Error: {error}" if error is not None else "Error executing code"
        if err.getvalue().strip():
            value += "\n" + err.getvalue().strip()
    if out.truncated or err.truncated or len(value) > MAX_OUTPUT_CHARS:
        return value[: MAX_OUTPUT_CHARS - 30] + "\n[Notebook output truncated]"
    return value


def _serve(requests: BinaryIO, responses: BinaryIO) -> None:
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config

    directory = os.getcwd()
    config = Config()
    config.HistoryManager.enabled = False
    config.InteractiveShell.colors = "nocolor"
    shell = InteractiveShell.instance(config=config)
    while True:
        line = requests.readline(MAX_CELL_BYTES + 1)
        if not line or len(line) > MAX_CELL_BYTES:
            break
        payload = json.loads(line)
        value = _cell(shell, payload["code"], directory)
        frame = json.dumps(
            {"id": payload["id"], "output": value}, ensure_ascii=False
        ).encode("utf-8", "replace")
        responses.write(frame + b"\n")
        responses.flush()


def main() -> None:
    """Keep native stdout and notebook input separate from the control pipes."""
    with (
        os.fdopen(os.dup(0), "rb") as requests,
        os.fdopen(os.dup(1), "wb") as responses,
        open(os.devnull, "r+b", buffering=0) as sink,
    ):
        os.dup2(sink.fileno(), 0)
        os.dup2(sink.fileno(), 1)
        sys.stdin = io.StringIO()
        _serve(requests, responses)


if __name__ == "__main__":
    main()
