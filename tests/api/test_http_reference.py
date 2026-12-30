"""Keep the published HTTP reference tied to a clean, unstarted application."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from scripts import generate_http_reference as reference

if TYPE_CHECKING:
    from typing import Any

    import pytest

_DOCS = Path(__file__).resolve().parents[2] / "docs/docs/api_reference"


def test_default_routes_match_the_published_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local settings and optional deployment modes must not enter the index."""
    monkeypatch.setenv("PENGUIN_TOOL_ENVIRONMENT", "hosted")
    monkeypatch.setenv("PENGUIN_PUBLIC_ENDPOINTS", "/api/v1/projects")
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "unused"))
    # Startup would reject these overlapping credentials if inherited.
    monkeypatch.setenv("PENGUIN_API_KEYS", "fixture-key")
    monkeypatch.setenv("LINK_API_KEY", "fixture-key")
    monkeypatch.chdir(tmp_path)
    actual = reference.build_reference()
    assert actual == (_DOCS / "http_routes.md").read_text(encoding="utf-8")
    assert not list(tmp_path.iterdir())
    assert "fixture-key" not in actual
    assert "| `POST /api/v1/projects` | Protected" in actual
    assert "| `GET /api/v1/health` | Public" in actual
    assert "- `/api/v1/chat/stream`" in actual
    assert "- `/api/v1/tasks/stream`" in actual
    assert actual.count("200 `text/event-stream`") >= 2
    assert actual.count("JSON `SessionTransfer`") == 2
    assert "header `Content-Encoding`?" in actual
    assert "POST /api/v1/projects/create" not in actual
    assert "sessions/{session_id}/history" not in actual


def test_handwritten_operations_are_real() -> None:
    """Validate method and path together, including brace-delimited IDs."""
    manual = (_DOCS / "api_server.md").read_text(encoding="utf-8")
    index = (_DOCS / "http_routes.md").read_text(encoding="utf-8")
    operations = re.findall(r"`((?:GET|POST|PUT|PATCH|DELETE) /[^`]+)`", manual)
    assert "POST /api/v1/chat/message" in operations
    assert "GET /api/v1/conversations/{conversation_id}/history" in operations
    for operation in operations:
        assert f"| `{operation}` |" in index


def test_stale_check_does_not_modify_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = tmp_path / "ref.md"
    monkeypatch.setattr(reference, "_DESTINATION", document)
    monkeypatch.setattr(reference, "build_reference", lambda: "fresh\n")
    assert reference.main(["--check"]) == 1
    assert not document.exists()
    document.write_text("stale", encoding="utf-8")
    assert reference.main(["--check"]) == 1
    assert document.read_bytes() == b"stale"
    assert reference.main([]) == 0
    assert document.read_bytes() == b"fresh\n"
    assert reference.main(["--check"]) == 0


def test_render_does_not_copy_examples_or_parameter_defaults() -> None:
    operation: dict[str, Any] = {
        "parameters": [
            {
                "in": "query",
                "name": "filter",
                "schema": {"default": "sensitive"},
            }
        ],
        "description": "sensitive",
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/Payload"},
                    "example": "sensitive",
                },
            }
        },
        "responses": {"204": {"description": "sensitive"}},
    }
    result = reference.render_reference(
        {"paths": {"/one/{id}": {"patch": operation}}}, [], set()
    )
    assert "query `filter`?" in result
    assert "JSON `Payload`?" in result
    assert "204" in result
    assert "sensitive" not in result


def test_streaming_and_transfer_contracts_resolve() -> None:
    from penguin.web.app import create_app

    app = create_app()
    spec = app.openapi()
    assert app.state.core is None
    assert app.state.startup.phase == "idle"
    paths = spec["paths"]
    for path, verb in (
        ("/api/v1/events/sse", "get"),
        ("/api/v1/link/child-events", "post"),
    ):
        assert set(paths[path][verb]["responses"]["200"]["content"]) == {
            "text/event-stream"
        }
    session = "/api/v1/link/session/{session_id}"
    restore = paths[f"{session}/import"]["put"]["requestBody"]
    exported = paths[f"{session}/export"]["get"]["responses"]["200"]
    ref = restore["content"]["application/json"]["schema"]["$ref"]
    assert ref == exported["content"]["application/json"]["schema"]["$ref"]
    assert ref.rsplit("/", 1)[-1] in spec["components"]["schemas"]
    assert restore["required"] is True
