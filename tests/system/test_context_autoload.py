"""Project document priority, token caps and the disabled contributor facade."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

import penguin.system as system
from penguin.config_context import ContextPolicy
from penguin.system import context_contributors
from penguin.system.context_window import ContextWindowManager
from penguin.system.state import PenguinState


def _window(**settings: object) -> ContextWindowManager:
    return ContextWindowManager(
        policy=ContextPolicy.model_validate(settings), config_obj={}, token_counter=len
    )


def test_public_system_exports_resolve() -> None:
    assert all(hasattr(system, name) for name in system.__all__)
    assert system.PenguinState is PenguinState


def test_disabled_contributors_ignore_inputs_and_keep_results_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert context_contributors.CONTEXT_CONTRIBUTORS_ENABLED is False
    read = Mock(side_effect=AssertionError("unexpected read"))
    monkeypatch.setattr(Path, "open", read)
    content, status = context_contributors.assemble_smart_context(
        touched_files=["example"], token_budget=12
    )
    assert content == "" and status["status"] == "disabled"
    status.clear()
    manager = context_contributors.get_contributor_manager("example")
    second, info = manager.assemble_context_content(["anything"])
    assert not second and info["status"] == "disabled"
    read.assert_not_called()


def test_document_priority_ignores_empty_candidates(tmp_path: Path) -> None:
    window = _window()
    assert window.load_project_instructions(str(tmp_path))[0] == ""
    for name in ("README.md", "AGENTS.md", "PENGUIN.md"):
        body = f"Instructions from {name}"
        (tmp_path / name).write_text(body, encoding="utf-8")
        content, info = window.load_project_instructions(str(tmp_path))
        assert content == body
        assert info["loaded_files"] == [name]
        assert info["total_tokens"] == len(body)
        assert not info["truncated"]
    (tmp_path / "PENGUIN.md").write_text("  \n", encoding="utf-8")
    assert window.load_project_instructions(str(tmp_path))[1]["loaded_files"] == [
        "AGENTS.md"
    ]


@pytest.mark.parametrize(
    "settings",
    [
        {"autoload_project_docs": False},
        {"project_context": {"retrieval": "off"}},
        {"project_context": {"max_tokens": 0}},
        {"project_context": {"autoload_budget": 0.0}},
    ],
)
def test_disabled_automatic_instructions(
    tmp_path: Path, settings: dict[str, object]
) -> None:
    (tmp_path / "AGENTS.md").write_text("do not read", encoding="utf-8")
    text, info = _window(**settings).load_project_instructions(str(tmp_path))
    assert not text and not info["loaded_files"] and info["total_tokens"] == 0


@pytest.mark.parametrize("retrieval", ["selective", "eager"])
def test_truncated_project_instructions_report_retained_text(
    tmp_path: Path, retrieval: str
) -> None:
    (tmp_path / "PENGUIN.md").write_text("abc" * 1000, encoding="utf-8")
    window = _window(project_context={"max_tokens": 100, "retrieval": retrieval})
    text, info = window.load_project_instructions(str(tmp_path))
    assert text.startswith("abc") and text.endswith("…")
    assert info["truncated"] is True
    assert info["total_tokens"] == len(text) <= 100
