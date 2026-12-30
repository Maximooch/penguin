"""Compare built distributions with the Git-tracked Python runtime and data.

Run from a source checkout with uv run --no-project scripts/check_distribution.py
after uv build. This check reads archive member names without importing Penguin,
extracting files or starting a model.
"""

from __future__ import annotations

import argparse
import subprocess
import tarfile
import zipfile
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

import tomllib

__all__ = ["check", "main"]

_ROOT = Path(__file__).resolve().parents[1]


def _expected_runtime() -> set[str]:
    """Keep generated and untracked files outside the release boundary."""
    with (_ROOT / "pyproject.toml").open("rb") as config:
        patterns = tomllib.load(config)["tool"]["setuptools"]["package-data"]["penguin"]
    tracked = (
        subprocess.check_output(
            ["git", "ls-files", "-z", "--", "penguin"],
            cwd=_ROOT,
        )
        .decode("utf-8")
        .split("\0")
    )
    expected = set()
    for name in filter(None, tracked):
        path = PurePosixPath(name)
        if name.startswith("penguin/tools/notes/"):
            continue
        if path.suffix == ".py":
            expected.add(name)
        elif any(fnmatchcase(name, "penguin/" + pattern) for pattern in patterns):
            expected.add(name)
    if not {"penguin/__init__.py", "penguin/web/static/index.html"} <= expected:
        raise ValueError("No tracked Penguin runtime and web page found")
    return expected


def _members(path: Path) -> list[str]:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            return [item.filename for item in archive.infolist() if not item.is_dir()]
    with tarfile.open(path, mode="r:gz") as source:
        root = path.name.removesuffix(".tar.gz") + "/"
        files = []
        for item in source:
            if item.isdir():
                continue
            if not item.isfile() or not item.name.startswith(root):
                raise ValueError(f"Unexpected archive member {item.name!r}")
            files.append(item.name.removeprefix(root))
        return files


def check(path: Path, expected: set[str]) -> None:
    """Reject missing modules, undeclared runtime data and duplicate paths."""
    names = _members(path)
    if len(set(names)) != len(names):
        raise ValueError(f"Duplicate names in {path.name}")
    for name in names:
        if "\\" in name or any(part in {"", ".", ".."} for part in name.split("/")):
            raise ValueError(f"Invalid archive path {name!r}")
    actual = {name for name in names if name.startswith("penguin/")}
    if actual != expected:
        raise ValueError(
            f"{path.name} differs from the source tree. "
            f"Missing {sorted(expected - actual)!r}. "
            f"Unexpected {sorted(actual - expected)!r}."
        )
    print(f"{path.name} contains all {len(actual)} expected runtime files")


def main() -> None:
    """Inspect exactly one source archive and one wheel from this build."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path, nargs="?", default=_ROOT / "dist")
    args = parser.parse_args()
    expected = _expected_runtime()
    for pattern in ("*.tar.gz", "*.whl"):
        files = list(args.dist.glob(pattern))
        if len(files) != 1:
            raise SystemExit(f"Expected one {pattern} under {args.dist}")
        check(files[0], expected)


if __name__ == "__main__":
    main()
