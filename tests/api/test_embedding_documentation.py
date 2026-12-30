"""Public import and call-signature checks for documented Python examples."""

from __future__ import annotations

import ast
import inspect
import re
from importlib import import_module
from pathlib import Path

import pytest

from penguin import (
    ChatOptions,
    PenguinAgent,
    PenguinAPI,
    PenguinClient,
    PenguinCore,
    TaskOptions,
)
from penguin.agent import PenguinAgentAsync

_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "page",
    [
        "README.md",
        "docs/docs/usage/python_api_reference.md",
        "docs/docs/api_reference/python_api_reference.md",
        "docs/docs/usage/project_management.md",
    ],
)
def test_documented_python_calls_match_public_signatures(page: str) -> None:
    markdown = (_ROOT / page).read_text(encoding="utf-8")
    if page == "README.md":
        markdown = markdown.split("### Quick Python Example", 1)[1].split(
            "## Installation", 1
        )[0]
    if page.endswith("/project_management.md"):
        markdown = markdown.split("### Clarification-aware task execution", 1)[1].split(
            "### Additional notes", 1
        )[0]
    sources = re.findall(r"```python\n(.*?)\n```", markdown, re.DOTALL)
    assert sources
    methods = {
        "agent": PenguinAgent,
        "api": PenguinAPI,
        "client": PenguinClient,
        "client.core": PenguinCore,
        "core": PenguinCore,
    }
    constructors = {
        cls.__name__: cls
        for cls in (
            PenguinAgent,
            PenguinAgentAsync,
            PenguinClient,
            PenguinAPI,
            TaskOptions,
            ChatOptions,
        )
    }
    for source in sources:
        tree = ast.parse(source)
        compile(tree, page, "exec")
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                "penguin"
            ):
                module = import_module(node.module)
                for name in node.names:
                    assert getattr(module, name.name) is not None
            if not isinstance(node, ast.Call):
                continue
            target = ast.unparse(node.func)
            args = [None] * len(node.args)
            kwargs = {item.arg: None for item in node.keywords}
            parent, _, attr = target.rpartition(".")
            if parent in methods:
                method = getattr(methods[parent], attr)
                inspect.signature(method).bind(None, *args, **kwargs)
            elif target in constructors:
                inspect.signature(constructors[target]).bind(*args, **kwargs)
