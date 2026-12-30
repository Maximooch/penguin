"""Explicit local operator commands for static Agent Skills packages."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from penguin.skills.bundle import BundleError, local_bundle, scaffold
from penguin.skills.install import install, remove
from penguin.skills.remote import fetch_github, verify_digest
from penguin.skills.scanner import review_bundle

if TYPE_CHECKING:
    from collections.abc import Sequence

    from penguin.skills.bundle import Bundle

__all__ = ["main"]


def _terminal() -> bool:
    return bool(sys.stdin and sys.stderr and sys.stdin.isatty() and sys.stderr.isatty())


def _confirm(expected: str) -> None:
    if not _terminal():
        raise BundleError("Review the package at a local interactive terminal")
    print(f"Type {expected} to install this snapshot", file=sys.stderr, flush=True)
    if sys.stdin.readline(256).rstrip("\r\n") != expected:
        raise BundleError("Installation cancelled")


def _review(package: Bundle, repository: str | None) -> bool:
    if repository:
        print(f"Source owner and repository  {repository}", file=sys.stderr)
    print(f"Skill  {package.name}", file=sys.stderr)
    print(f"SHA-256  {package.digest}", file=sys.stderr)
    print(f"Files  {len(package.files)} ({package.size} bytes)", file=sys.stderr)
    for path, _ in package.files:
        print(f"  {json.dumps(path)}", file=sys.stderr)
    diagnostics = review_bundle(package)
    for item in diagnostics:
        print(
            f"  {item.code}  {json.dumps(item.path)}  {item.message}", file=sys.stderr
        )
    print(
        "Static checks can miss unsafe code. Inspect the instructions and resources "
        "before use.",
        file=sys.stderr,
    )
    return bool(diagnostics)


def _install(args: argparse.Namespace) -> None:
    repository = None
    if "://" in args.source:
        if not _terminal():
            raise BundleError("GitHub imports require a local interactive terminal")
        if args.sha256 is None and not args.preview:
            raise BundleError("Use --preview first, then supply --sha256 DIGEST")
        repository, package = fetch_github(
            args.source,
            ref=args.ref or "HEAD",
            subdir=args.subdir,
            expected=args.sha256,
        )
    else:
        if args.ref is not None:
            raise BundleError("--ref requires an HTTPS GitHub repository URL")
        package = local_bundle(Path(args.source), subdir=args.subdir)
        if args.sha256 is not None:
            verify_digest(package.digest, args.sha256)
    findings = _review(package, repository)
    if args.preview:
        return
    if repository:
        _confirm(repository)
    elif findings and not args.sha256:
        if not _terminal():
            raise BundleError("Review local scripts with --preview and supply --sha256")
        _confirm(package.name)
    print(f"Installed {install(package)}")


def main(argv: Sequence[str]) -> int:
    """Manage user skills without initializing a provider, web service or project."""
    parser = argparse.ArgumentParser(prog="penguin skill", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create an editable user skill")
    create.add_argument("name")
    create.add_argument("--description")
    add = commands.add_parser(
        "install", help="Review and install a static skill", allow_abbrev=False
    )
    add.add_argument("source", help="Directory, ZIP, TAR or HTTPS GitHub repository")
    add.add_argument(
        "--preview", action="store_true", help="Show checks and digest without writing"
    )
    add.add_argument("--sha256", help="Expected digest, required for GitHub installs")
    add.add_argument("--ref", help="GitHub revision, defaults to HEAD")
    add.add_argument("--subdir", help="Select one skill within the source")
    delete = commands.add_parser(
        "remove", help="Archive and retire an installed user skill"
    )
    delete.add_argument("name")
    try:
        args = parser.parse_args(argv)
        if args.command == "create":
            print(
                f"Created {install(scaffold(args.name, args.description)) / 'SKILL.md'}"
            )
        elif args.command == "remove":
            backup = remove(args.name)
            print(f'Removed {args.name}. Restore with penguin skill install "{backup}"')
        else:
            _install(args)
    except SystemExit as exc:
        return int(exc.code or 0)
    except (EOFError, KeyboardInterrupt):
        print("Skill operation interrupted", file=sys.stderr)
        return 130
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError:
        print(
            "Check skill paths, ownership and local file permissions", file=sys.stderr
        )
        return 1
    return 0
