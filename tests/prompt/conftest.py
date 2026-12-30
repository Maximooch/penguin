"""Print deltas on the ordinary pytest CI path, including failed comparisons."""

from __future__ import annotations

from typing import Any


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """Show public golden size changes without writing any external files."""
    rows = [
        value
        for status in ("passed", "failed")
        for report in terminalreporter.stats.get(status, [])
        for name, value in getattr(report, "user_properties", ())
        if name == "prompt_size"
    ]
    if rows:
        terminalreporter.write_sep("-", "Reviewed prompt deltas")
        for row in rows:
            terminalreporter.write_line(row)
