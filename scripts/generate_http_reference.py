"""Generate the HTTP operation index without starting a Penguin runtime."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

__all__ = ["build_reference", "main", "render_reference"]

_ROOT = Path(__file__).resolve().parents[1]
_DESTINATION = _ROOT / "docs/docs/api_reference/http_routes.md"
_METHODS = ("get", "post", "put", "patch", "delete", "options", "head", "trace")
_COMMAND = "uv run scripts/generate_http_reference.py"


def _sockets(routes: Iterable[Any], prefix: str = "") -> Iterator[str]:
    """Read direct Starlette routes and lazily included FastAPI routers."""
    from starlette.routing import WebSocketRoute

    for route in routes:
        if isinstance(route, WebSocketRoute):
            yield prefix + route.path
        elif router := getattr(route, "original_router", None):
            nested = getattr(getattr(route, "include_context", None), "prefix", "")
            yield from _sockets(router.routes, prefix + nested)


def _code(text: str) -> str:
    """Keep route parameters and generated schema names literal in MDX."""
    if any(char in text for char in "`|\r\n"):
        raise ValueError(f"Invalid code cell {text!r}")
    return f"`{text}`"


def _model(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return schema["$ref"].rsplit("/", 1)[-1]
    for field in ("anyOf", "oneOf", "allOf"):
        if choices := schema.get(field):
            return " / ".join(_model(choice) for choice in choices)
    if schema.get("type") == "array":
        return f"list[{_model(schema.get('items', {}))}]"
    return schema.get("type", "unspecified")


def _params(item: dict[str, Any], operation: dict[str, Any]) -> str:
    parts = {}
    for param in [*item.get("parameters", []), *operation.get("parameters", [])]:
        location = param["in"]
        if location == "path":
            continue
        name = param["name"]
        parts[location, name] = f"{location} {_code(name)}" + (
            "" if param.get("required") else "?"
        )
    return ", ".join(parts[key] for key in sorted(parts)) or "—"


def _payloads(owner: dict[str, Any]) -> str:
    parts = []
    for mime, spec in sorted(owner.get("content", {}).items()):
        label = "JSON" if mime == "application/json" else _code(mime)
        model = _model(spec.get("schema", {}))
        if model != "unspecified":
            label += " " + _code(model)
        parts.append(label)
    return ", ".join(parts)


def _body(operation: dict[str, Any]) -> str:
    body = operation.get("requestBody", {})
    if payload := _payloads(body):
        return payload + ("" if body.get("required") else "?")
    return "—"


def _responses(operation: dict[str, Any]) -> str:
    values = []
    for status, response in sorted(operation.get("responses", {}).items()):
        suffix = _payloads(response) if status.startswith("2") else ""
        values.append(f"{status} {suffix}".strip())
    return ", ".join(values) or "—"


def render_reference(
    schema: dict[str, Any], sockets: Iterable[str], public_paths: set[str]
) -> str:
    """Render only structural OpenAPI fields, excluding examples and defaults."""
    groups: dict[str, list[str]] = defaultdict(list)
    for path, item in sorted(schema["paths"].items()):
        name = path.removeprefix("/api/v1/").partition("/")[0]
        group = f"/api/v1/{name}" if path.startswith("/api/v1/") else "Other paths"
        for method in _METHODS:
            if method not in item:
                continue
            operation = item[method]
            access = "Public" if path in public_paths else "Protected"
            cells = [
                _code(f"{method.upper()} {path}"),
                access,
                _params(item, operation),
                _body(operation),
                _responses(operation),
            ]
            groups[group].append("| " + " | ".join(cells) + " |")
    rows = sum(map(len, groups.values()))
    lines = [
        "# HTTP operations",
        "",
        f"Penguin declares {rows} HTTP operations on {len(schema['paths'])} paths.",
        "This index covers the default app before startup. Optional services can",
        "add routes at startup. Check the running server's `/openapi.json` for",
        "field constraints and `components.schemas` for the named models.",
        "",
        "Public and protected describe the default HTTP authentication middleware.",
        "Handlers can require additional credentials, signatures or ownership.",
        "A question mark marks an optional input. Path parameters are required.",
        "A dash means the schema leaves that field unspecified. Handlers may read",
        "raw bodies, stream responses or return errors beyond those declared here.",
        "",
        "See [API server](api_server.md) for authentication, readiness and examples.",
        f"Regenerate with `{_COMMAND}`. Append `--check` to verify the index.",
        "",
        "## WebSockets",
        "",
        "These paths come from the router. OpenAPI describes only HTTP operations.",
        "Authenticate before the handshake using the client guidance in",
        "[Web interface](../usage/web_interface.md).",
        "",
        *(f"- {_code(path)}" for path in sorted(sockets)),
    ]
    for group, entries in sorted(groups.items()):
        lines += [
            "",
            f"## {group}",
            "",
            "| Operation | Access | Other parameters | Request body | Responses |",
            "| --- | --- | --- | --- | --- |",
            *entries,
        ]
    return "\n".join(lines) + "\n"


def _snapshot(destination: Path) -> None:
    """Run in an isolated child so application imports cannot persist state."""
    os.chdir(destination.parent)
    from penguin.web.app import create_app

    app = create_app()
    schema = app.openapi()
    public = {
        path
        for path in schema["paths"]
        if app.state.auth_config.is_public_endpoint(path)
    }
    result = render_reference(schema, _sockets(app.routes), public)
    destination.write_text(result, encoding="utf-8", newline="\n")


def build_reference() -> str:
    """Build using a clean profile, with no inherited credentials or dotenv."""
    with tempfile.TemporaryDirectory(prefix="penguin-http-") as directory:
        root = Path(directory).resolve()
        result = root / "http_routes.md"
        env = {
            key: value
            for key, value in os.environ.items()
            if key.upper()
            in {
                "PATH",
                "SYSTEMROOT",
                "SYSTEMDRIVE",
                "WINDIR",
                "PATHEXT",
                "COMSPEC",
            }
        }
        env.update(
            HOME=str(root),
            USERPROFILE=str(root),
            APPDATA=str(root / "roaming"),
            LOCALAPPDATA=str(root / "local"),
            XDG_CONFIG_HOME=str(root / ".config"),
            PENGUIN_WORKSPACE=str(root / "workspace"),
            PENGUIN_PROJECT_ROOT=str(root),
            PENGUIN_CONFIG_PATH=str(root / "config.yml"),
            PYTHON_DOTENV_DISABLED="1",
            PYTHONNOUSERSITE="1",
            PYTHONUTF8="1",
            TMP=directory,
            TEMP=directory,
            TMPDIR=directory,
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.generate_http_reference",
                "--snapshot",
                str(result),
            ],
            env=env,
            cwd=_ROOT,
            check=True,
            timeout=90,
        )
        return result.read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """Regenerate the tracked document or detect drift without writing it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--snapshot", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.snapshot:
        _snapshot(args.snapshot)
        return 0
    expected = build_reference()
    if args.check:
        if (
            _DESTINATION.is_file()
            and _DESTINATION.read_text(encoding="utf-8") == expected
        ):
            return 0
        print(f"HTTP reference is stale. Run {_COMMAND}", file=sys.stderr)
        return 1
    _DESTINATION.write_text(expected, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
