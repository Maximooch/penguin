"""Verify multiple attachments without a running provider, server or photos."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from PIL import Image

from penguin.web.routes import _extract_paths_from_parts, _materialize_image_paths

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("uri", [False, True])
def test_multiple_attachments_preserve_order(tmp_path: Path, uri: bool) -> None:
    files = [tmp_path / name for name in ("first one.png", "second.png")]
    for path, color in zip(files, ["green", "blue"], strict=True):
        Image.new("RGB", (2, 2), color=color).save(path)
    parts = [
        {
            "type": "image_url",
            "image_path": path.as_uri() if uri else str(path),
        }
        for path in [*files, files[0]]
    ]
    context, extracted = _extract_paths_from_parts(parts, directory=str(tmp_path))
    paths, created = _materialize_image_paths(extracted, directory=str(tmp_path))
    assert context == []
    assert paths == [str(path) for path in files]
    assert not created
