"""The pages handling local authentication load only pinned code."""

from __future__ import annotations

import base64
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

_STATIC = Path(__file__).resolve().parents[2] / "penguin" / "web" / "static"


class _Assets(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.external: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        params = dict(attrs)
        src = params.get("src" if tag == "script" else "href")
        if tag not in {"script", "link"} or not src:
            return
        if src.startswith("/static/"):
            asset = _STATIC / src.removeprefix("/static/")
            assert asset.is_file() and asset.resolve().parent == _STATIC
            return
        assert tag == "script"
        match = re.fullmatch(
            r"https://cdn\.jsdelivr\.net/npm/(vue|marked)@\d+\.\d+\.\d+/[\w./-]+",
            src,
        )
        assert match and params.get("crossorigin") == "anonymous"
        algorithm, digest = (params.get("integrity") or "").split("-", 1)
        assert algorithm == "sha384"
        assert len(base64.b64decode(digest, validate=True)) == 48
        self.external.append(match[1])


@pytest.mark.parametrize(
    ("page", "expected"),
    [("authorize", []), ("index", ["vue", "marked"]), ("dashboard", ["vue"])],
)
def test_assets(page: str, expected: list[str]) -> None:
    """Prevent floating script URLs and new third-party bootstrap dependencies."""
    parser = _Assets()
    parser.feed((_STATIC / f"{page}.html").read_text(encoding="utf-8"))
    parser.close()
    assert parser.external == expected
