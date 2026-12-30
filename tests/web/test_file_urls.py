"""Local URL attachments agree across image and document inputs."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from penguin.web import routes
from penguin.web.services.file_urls import local_file_url

if TYPE_CHECKING:
    from pathlib import Path


def test_local_urls_decode_once_and_drop_only_real_query_or_fragment(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hash # percent %23 and space.txt"
    path.write_text("context", encoding="utf-8")
    url = path.as_uri() + "?line=5#section"
    for value in (url, url.replace("file:///", "file://localhost/")):
        assert local_file_url(value) == str(path)
        assert routes._resolve_context_file_path(value, directory=None) == str(path)
        images, created = routes._materialize_image_paths(
            [value], directory=str(tmp_path)
        )
        assert images == [str(path)]
        assert not created


@pytest.mark.parametrize(
    "url",
    [
        "file://remote/share/asset",
        "file:////remote/share/asset",
        "file://user@host/path",
        "file:///bad%00path",
        "file://[broken",
        "file:relative/file.txt",
    ],
)
def test_remote_or_invalid_file_urls_never_become_local_inputs(
    url: str, tmp_path: Path
) -> None:
    assert local_file_url(url) is None
    assert routes._resolve_context_file_path(url, directory=str(tmp_path)) is None
    assert routes._normalize_context_files([url], directory=str(tmp_path)) == []
    paths, created = routes._materialize_image_paths([url], directory=str(tmp_path))
    assert not paths and not created
