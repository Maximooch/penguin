"""Read actual artifacts and run regressions against disposable Git inputs."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

from penguin.runtime import code_verifier
from penguin.runtime.verifiers import CodeCheck, FileCheck, capture, check_file

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("reader", "data", "expected", "reason"),
    [
        ("json", b'{"ok":true}', {"ok": True}, "reader_confirmed"),
        ("json", b'{"ok":1}', {"ok": True}, "content_mismatch"),
        ("json", b'{"x":1,"x":2}', {"x": 2}, "reader_rejected"),
        ("json", b'{"x": NaN}', {"x": 0}, "reader_rejected"),
        ("csv", b"name,n\nbob,1\n", {"name": "bob", "n": "1"}, "reader_confirmed"),
        ("csv", b"name,n\nbob\n", {"name": "bob"}, "invalid_row"),
        ("csv", b"name,name\nbob,1\n", {"name": "bob"}, "invalid_header"),
        ("csv", b"name,n\n", {"name": "bob"}, "content_mismatch"),
        ("csv", b" ", {"name": "bob"}, "empty_artifact"),
    ],
)
def test_real_reader_and_expected_values(
    tmp_path: Path, reader: str, data: bytes, expected: dict, reason: str
) -> None:
    check = FileCheck(
        criterion="report", reader=reader, path="report", expected=expected
    )
    (tmp_path / "report").write_bytes(data)
    assert check_file(check, capture(check, tmp_path, tmp_path)).reason == reason


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(root),
            *args,
        ],
        text=True,
    ).strip()


@pytest.fixture
def code_project(tmp_path: Path) -> tuple[Path, CodeCheck]:
    root = tmp_path / "project"
    root.mkdir()
    app = root / "app.py"
    app.write_text(
        "import sys\ndef fix(n): return n-1\n"
        "if __name__ == '__main__': print(fix(int(sys.argv[1])))\n"
    )
    _git(root, "init", "-q")
    _git(root, "add", "app.py")
    _git(root, "commit", "-qm", "baseline")
    test = tmp_path / "approved.py"
    test.write_text(
        "from app import fix\n"
        "def test_fix(): assert fix(1) == 2\n"
        "def test_known(): assert 1 == 2\n"
        "def test_other(): assert abs(fix(0)) == 1\n"
    )
    check = CodeCheck(
        criterion="fix the offset",
        base_revision=_git(root, "rev-parse", "HEAD"),
        inputs=("app.py",),
        validator=test,
        regression="test_fix",
        entrypoint="app.py",
        arguments=("10",),
        expected_stdout="11",
    )
    app.write_text(app.read_text().replace("n-1", "n+1"))
    return root, check


def test_verify_real_regression_and_usage(code_project: tuple[Path, CodeCheck]) -> None:
    root, check = code_project
    snapshot = capture(check, root, root)
    result = code_verifier.check_code(check, snapshot, root)
    assert result.outcome == "passed", result
    assert result.counts == {
        "baseline_failures": 2,
        "remaining_failures": 1,
        "executed": 3,
        "usage_exit_code": 0,
    }
    assert result.details["remaining"] == ["test_known"]
    assert snapshot.revision == check.base_revision
    assert "n+1" in (root / "app.py").read_text()
    assert not (root / "test_penguin_verifier.py").exists()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("empty", "empty_collection"),
        ("clean_base", "regression_not_reproduced"),
        ("new", "new_failures"),
        ("usage", "usage_failed"),
        ("missing", "missing_test_report"),
    ],
)
def test_invalid_test_observations_do_not_pass(
    code_project: tuple[Path, CodeCheck],
    fault: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, check = code_project
    if fault == "empty":
        check.validator.write_text("pass")
    elif fault == "clean_base":
        check = check.model_copy(update={"regression": "test_other"})
    elif fault == "new":
        check.validator.write_text(
            check.validator.read_text() + "def test_regressed(): assert fix(3) == 2\n"
        )
    elif fault == "usage":
        check = check.model_copy(update={"expected_stdout": "12"})
    else:
        monkeypatch.setattr(code_verifier, "_run", lambda *a: (0, b"all tests passed"))
    result = code_verifier.check_code(check, capture(check, root, root), root)
    assert result.outcome != "passed" and result.reason == reason
