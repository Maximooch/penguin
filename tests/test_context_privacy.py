"""Guard against checking local startup credentials into troubleshooting notes."""

from __future__ import annotations

import re
from pathlib import Path

_BOOTSTRAP_CREDENTIAL = re.compile(
    r"(?:local_token=|startup token \(debug fallback\):\s*)[a-z0-9_-]{18,}", re.I
)


def test_bug_notes_exclude_startup_credentials() -> None:
    """Report only file names so failure output cannot repeat a credential."""
    root = Path(__file__).resolve().parents[1] / "context" / "bugs"
    offenders = [
        path.name
        for path in root.iterdir()
        if path.is_file()
        and path.suffix.lower() in {".txt", ".md", ".log"}
        and _BOOTSTRAP_CREDENTIAL.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders
