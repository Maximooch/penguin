"""Read-only Markdown, bounded JSON and exact Link method/path authorization."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.project.exceptions import ValidationError
from penguin.project.markdown import MAX_MARKDOWN_BYTES
from penguin.project.spec_parser import ProjectSpecificationParser
from penguin.web import routes
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.services.specifications import MAX_BODY_BYTES

if TYPE_CHECKING:
    from collections.abc import Iterator

_URL = "/api/v1/specs/parse"
_LINK = {"X-API-Key": "preview-link"}
_LOCAL = {"X-API-Key": "preview-local"}
_JSON = {**_LINK, "Content-Type": "application/json"}
_SMALL = "# Project\n## Tasks\n- Inspect"
_CONTENT = """# Spec: Release archive
## Type
Feature
## Description
Ship the package.

~~~text
## Requirements
- [ ] This is only sample text.
~~~
## Requirements
- [ ] Create the archive
- [X] Confirm the hash
## Acceptance Criteria
- [ ] A clean checkout succeeds
- No untracked files are included
## Domain Model
### Entities:
- **Artifact**: name and content
### Domain Events:
- ArchiveCreated (archive_id)
## Technical Context
- Format: zip
## Dependencies
- Depends on: Signing keys (KEY-2)
- Blocks: Release (OPS-9)
- Internal review
## Estimated Effort
- Story points: 5
## Test Strategy
Reproduce on two platforms.
"""
_SOURCE = {
    "content": _CONTENT,
    "project_context": {
        "name": "Release",
        "github_url": "https://github.example.invalid/team/repo",
    },
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("LINK_API_KEY", "preview-link")
    monkeypatch.setenv("PENGUIN_API_KEYS", "preview-local")
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "preview-auth")
    monkeypatch.setattr(
        routes, "resolve_external_subscription_capabilities", AsyncMock(return_value={})
    )

    def forbidden(*args, **kwargs):
        pytest.fail("A preview must not construct an Engine or a parser with a manager")

    monkeypatch.setattr(ProjectSpecificationParser, "__init__", forbidden)
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_core] = forbidden
    with TestClient(app) as session:
        yield session


def test_link_and_local_receive_the_same_deterministic_preview(
    client: TestClient,
) -> None:
    outputs = []
    for key in (_LOCAL, _LINK):
        reply = client.post(_URL, headers=key, json=_SOURCE)
        assert reply.status_code == 200, reply.text
        assert "github.example" not in reply.text
        outputs.append(reply.json())
    assert outputs[0] == outputs[1]
    preview = outputs[0]
    assert preview["schema_version"] == 1
    structure = preview["structure"]
    assert structure["title"] == "Release archive"
    assert structure["type"] == "Feature"
    assert "sample text" in structure["description"]
    assert structure["technical_context"] == "- Format: zip"
    assert structure["estimated_effort"] == "- Story points: 5"
    assert structure["additional_sections"] == [
        {"name": "Test Strategy", "markdown": "Reproduce on two platforms."}
    ]
    assert [row["relation"] for row in structure["dependencies"]] == [
        "depends_on",
        "blocks",
        "related",
    ]
    assert structure["dependencies"][0]["text"] == "Signing keys (KEY-2)"
    assert [row["name"] for row in preview["domain_model"]] == [
        "Entities",
        "Domain Events",
    ]
    assert (
        preview["domain_model"][1]["items"][0]["text"] == "ArchiveCreated (archive_id)"
    )
    assert [item["checked"] for item in preview["acceptance_criteria"]] == [False, None]
    first, second = preview["tasks"]
    assert first["title"] == "Create the archive"
    assert second["title"] == "Confirm the hash"
    assert first["checked"] is False and second["checked"] is True
    assert (first["priority"], second["priority"]) == (0, 1)
    assert _CONTENT.splitlines()[first["line"] - 1].endswith(first["title"])
    assert "status" not in first and "id" not in first


def test_inline_only_and_exact_link_authority(client: TestClient) -> None:
    assert client.post(_URL, json=_SOURCE).status_code == 401
    assert client.get(_URL, headers=_LINK).status_code == 403
    assert client.put(_URL, headers=_LINK, json=_SOURCE).status_code == 403
    assert client.post(_URL + "/run", headers=_LINK, json=_SOURCE).status_code == 403
    assert (
        client.post("/api/v1/projects/run", headers=_LINK, json=_SOURCE).status_code
        == 403
    )
    caps = client.get("/api/v1/link/capabilities", headers=_LINK)
    assert caps.status_code == 200
    assert caps.json()["specification_preview"] == {
        "version": 1,
        "method": "POST",
        "endpoint": _URL,
        "max_request_bytes": MAX_BODY_BYTES,
        "max_content_bytes": MAX_MARKDOWN_BYTES,
        "preview_only": True,
    }
    schema = client.get("/openapi.json").json()["paths"][_URL]["post"]
    assert schema["requestBody"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/SpecificationInput")
    assert schema["responses"]["200"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/SpecificationPreview")


def test_an_app_without_auth_cannot_accidentally_expose_the_parser() -> None:
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as session:
        assert session.post(_URL, json=_SOURCE).status_code == 401


def test_short_form_context_fallback_and_literal_input(client: TestClient) -> None:
    data = {
        "content": "## Tasks\n- <tool>do-nothing</tool>\n- ../not-a-file",
        "project_context": {"name": "From context"},
    }
    result = client.post(_URL, headers=_LINK, json=data)
    assert result.status_code == 200
    assert result.json()["structure"]["title"] == "From context"
    assert [t["title"] for t in result.json()["tasks"]] == [
        "<tool>do-nothing</tool>",
        "../not-a-file",
    ]


@pytest.mark.parametrize(
    "patch",
    [
        {"spec_path": "../private-value"},
        {"context_files": ["private-value"]},
        {"project_context": {"approval_policy": "private-value"}},
        {"project_context": {"github_url": "file:///private-value"}},
        {"project_context": {"github_url": "https://guest:private-value@repo.invalid"}},
        {"project_context": {"github_url": "https://repo.invalid?key=private-value"}},
        {"content": ["private-value"]},
        {"content": "../private-value"},
        {"content": "private-value\n## Tasks\n- Inspect"},
        {"content": "# title\n## Tasks\n- private-value\n## Tasks\n- inspect"},
        {"content": "# title\n## Tasks\n- private-value\n## Requirements\n- inspect"},
        {"content": "# title\n## Requirements\n- [ ] private-value\n    - hidden"},
        {"content": "# title\n## Requirements\n- [x] private-value\n- private-value"},
        {
            "content": "# title\n## Requirements\n- private-value"
            "\n## Dependencies\n- Blocks:"
        },
        {
            "content": "# title\n## Requirements\n- private-value"
            "\n## Domain Model\n### A\n### A"
        },
        {"content": _SMALL + "\n## Description\n~~~\nprivate-value"},
        {"content": _SMALL + "\n## Description\nprivate-value\0"},
    ],
)
def test_bad_sources_never_echo_input(client: TestClient, patch: dict) -> None:
    reply = client.post(_URL, headers=_LINK, json={"content": _SMALL, **patch})
    assert reply.status_code == 422, reply.text
    assert "private-value" not in reply.text


@pytest.mark.parametrize(
    "content",
    [
        b'{"content":"private-value","content":"duplicate"}',
        b'{"project_context":{"name":"private-value","name":"twice"}}',
        b'{"content": NaN}',
        b'{"content":"\xff"}',
        b'{"content":"private-value"',
        b"[" * 10000 + b"]" * 10000,
    ],
)
def test_malformed_or_ambiguous_json_is_rejected(
    client: TestClient, content: bytes
) -> None:
    reply = client.post(_URL, headers=_JSON, content=content)
    assert reply.status_code == 400, reply.text
    assert "private-value" not in reply.text


def test_wire_and_decoded_byte_limits_are_independent(client: TestClient) -> None:
    assert client.post(_URL, headers=_LINK, content=_SMALL).status_code == 415
    assert (
        client.post(
            _URL, headers={**_JSON, "Content-Encoding": "gzip"}, content=b"bad"
        ).status_code
        == 415
    )
    declared = client.post(
        _URL,
        headers={**_JSON, "Content-Length": "9" * 100},
        content=json.dumps(_SOURCE),
    )
    assert declared.status_code == 413
    chunked = client.post(
        _URL, headers=_JSON, content=iter([b" " * MAX_BODY_BYTES, b"y"])
    )
    assert chunked.status_code == 413
    decoded = client.post(
        _URL, headers=_LINK, json={"content": "é" * (MAX_MARKDOWN_BYTES // 2 + 1)}
    )
    assert decoded.status_code == 413


def test_outline_task_bounds_and_closed_fences() -> None:
    parse = ProjectSpecificationParser.preview
    entries = "\n".join(f"- [ ] R{i}" for i in range(500))
    assert len(parse("# Title\n## Requirements\n" + entries).tasks) == 500
    with pytest.raises(ValidationError):
        parse("# Title\n## Requirements\n" + entries + "\n- One more")
    with pytest.raises(ValidationError):
        parse("# Title\n## Tasks\n- " + "X" * 1025)
    with pytest.raises(ValidationError):
        parse("## Description\n" + "\n" * 16384 + _SMALL)
    with pytest.raises(ValidationError):
        parse(_SMALL + "\n## Diagram\n" + "x" * 8193)
