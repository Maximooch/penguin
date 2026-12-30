"""Operator-invoked regression and CLI checks over two disposable source trees."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .verifiers import CodeCheck, Finding, Snapshot, digest, read_input

__all__ = ["check_code", "head_revision"]

_VALIDATOR = "test_penguin_verifier.py"


def _env() -> dict[str, str]:
    """Do not pass provider credentials, pytest hooks or Python import overrides."""
    return {
        k: os.environ[k]
        for k in (
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "LANG",
            "LC_ALL",
        )
        if k in os.environ
    }


def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        env={**_env(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        timeout=15,
        check=False,
    )
    if result.returncode:
        raise ValueError("Git input unavailable")
    return result.stdout


def head_revision(root: Path) -> str:
    """Record the checkout identity as well as the working file digests."""
    head = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
        raise ValueError("Missing Git revision")
    return head


def _baseline(root: Path, check: CodeCheck) -> dict[str, bytes]:
    base = check.base_revision
    if _git(root, "cat-file", "-t", base).strip() != b"commit":
        raise ValueError("Expected an immutable base commit")
    files = {}
    remaining = 16 * 1024 * 1024
    for name in check.inputs:
        entry = _git(root, "--literal-pathspecs", "ls-tree", "-z", base, "--", name)
        if not entry:  # New files need not exist in the baseline.
            continue
        header, path = entry.rstrip(b"\0").split(b"\t", 1)
        mode, kind, obj = header.decode().split()
        if mode not in {"100644", "100755"} or kind != "blob" or path.decode() != name:
            raise ValueError("Not a regular Git input")
        size = int(_git(root, "cat-file", "-s", obj))
        remaining -= size
        if remaining < 0:
            raise ValueError("Base inputs exceed limit")
        files[name] = _git(root, "cat-file", "blob", obj)
    return files


@dataclass(frozen=True)
class _Report:
    cases: set[str]
    failed: dict[str, str]


def _report(path: Path, exit_code: int) -> _Report | Finding:
    if exit_code == 5:
        return Finding("failed", "empty_collection")
    if not path.is_file():
        return Finding("unavailable", "missing_test_report")
    raw = read_input(path, limit=4 * 1024 * 1024)
    if b"<!" in raw or exit_code not in (0, 1):
        return Finding("unavailable", "invalid_test_report")
    try:
        rows = list(ElementTree.fromstring(raw).iter("testcase"))
    except ElementTree.ParseError:
        return Finding("unavailable", "invalid_test_report")
    names: set[str] = set()
    failures = {}
    for row in rows:
        name = row.get("name", "")
        if not name or name in names or row.find("error") is not None:
            return Finding("unavailable", "invalid_test_report")
        if row.find("skipped") is not None:
            return Finding("unavailable", "skipped_cases")
        names.add(name)
        failure = row.find("failure")
        if failure is not None:
            failures[name] = digest(failure.get("message", "").encode())
    if not names:
        return Finding("failed", "empty_collection")
    if bool(exit_code) != bool(failures):
        return Finding("unavailable", "inconsistent_test_report")
    return _Report(names, failures)


def _run(directory: Path, timeout: int, *args: str) -> tuple[int, bytes]:
    """Use the operator's installed interpreter, never a project dependency hook."""
    home = directory.parent / "home"
    home.mkdir(exist_ok=True)
    env = {
        **_env(),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONUTF8": "1",
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TEMP": str(home),
        "TMP": str(home),
        "TMPDIR": str(home),
    }
    command = [
        "uv",
        "run",
        "--no-config",
        "--no-project",
        "--offline",
        "--python",
        sys.executable,
        "python",
        *args,
    ]
    with tempfile.TemporaryFile() as stream:
        result = subprocess.run(
            command,
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        stream.seek(0)
        return result.returncode, stream.read(32769)


def _test(
    directory: Path, files: dict[str, bytes], validator: bytes, timeout: int
) -> _Report | Finding:
    directory.mkdir()
    for name, data in files.items():
        path = directory / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
    source = directory / _VALIDATOR
    source.write_bytes(validator)
    settings = directory.parent / f"{directory.name}.ini"
    settings.write_text("[pytest]\n", encoding="utf-8")
    report = directory.parent / f"{directory.name}.xml"
    code, _ = _run(
        directory,
        timeout,
        "-I",
        "-B",
        "-m",
        "pytest",
        "-q",
        "--noconftest",
        "--rootdir=.",
        "-c",
        str(settings),
        "-p",
        "no:cacheprovider",
        f"--junitxml={report}",
        _VALIDATOR,
    )
    if read_input(source) != validator or any(
        read_input(directory / name) != data for name, data in files.items()
    ):
        return Finding("stale", "verifier_inputs_changed")
    return _report(report, code)


def check_code(check: CodeCheck, snapshot: Snapshot, root: Path) -> Finding:
    """Reproduce a real regression, compare failures and exercise a CLI use case.

    This executes project code. Only an explicit local operator verification
    may call it. Temporary copies isolate source state, not operating privileges.
    """
    if not snapshot.validator:
        return Finding("unavailable", "missing_validator")
    try:
        baseline = _baseline(root, check)
        with tempfile.TemporaryDirectory(prefix="penguin-verify-") as temp:
            work = Path(temp).resolve()
            old = _test(
                work / "base", baseline, snapshot.validator, check.timeout_seconds
            )
            if isinstance(old, Finding):
                return old
            if check.regression not in old.failed:
                return Finding("failed", "regression_not_reproduced")
            candidate = work / "candidate"
            new = _test(
                candidate, snapshot.files, snapshot.validator, check.timeout_seconds
            )
            if isinstance(new, Finding):
                return new
            counts = {
                "executed": len(new.cases),
                "baseline_failures": len(old.failed),
                "remaining_failures": len(new.failed),
            }
            details = {
                "base_revision": check.base_revision,
                "changed_files": sorted(
                    name
                    for name, data in snapshot.files.items()
                    if baseline.get(name) != data
                ),
                "baseline": sorted(old.failed),
                "remaining": sorted(new.failed),
                "regression": check.regression,
            }
            if old.cases != new.cases:
                return Finding("failed", "collection_changed", counts, details)
            if check.regression in new.failed:
                return Finding("failed", "regression_persists", counts, details)
            if any(old.failed.get(k) != v for k, v in new.failed.items()):
                return Finding("failed", "new_failures", counts, details)
            code, output = _run(
                candidate,
                check.timeout_seconds,
                "-E",
                "-s",
                "-B",
                "-X",
                "utf8",
                check.entrypoint,
                *check.arguments,
            )
            counts["usage_exit_code"] = code
            details["stdout_digest"] = digest(output)
            if (
                code != 0
                or len(output) > 32768
                or output.decode("utf-8").rstrip("\r\n") != check.expected_stdout
            ):
                return Finding("failed", "usage_failed", counts, details)
            if read_input(candidate / _VALIDATOR) != snapshot.validator or any(
                read_input(candidate / k) != v for k, v in snapshot.files.items()
            ):
                return Finding("stale", "verifier_inputs_changed", counts, details)
            return Finding("passed", "regression_and_usage_confirmed", counts, details)
    except subprocess.TimeoutExpired:
        return Finding("unavailable", "checker_timeout")
    except (OSError, ValueError, RuntimeError):
        return Finding("unavailable", "checker_unavailable")
