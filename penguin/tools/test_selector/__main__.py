"""Run the test selector from an installed Penguin distribution."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from penguin.system.tool_environment import build_tool_environment
from penguin.tools.test_selector import select_impacted_tests

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Print the selection and optionally run the selected tests."""
    parser = argparse.ArgumentParser(description="Select affected local tests.")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--base", default="HEAD")
    parser.add_argument("changed_files", nargs="*")
    args = parser.parse_args(argv)
    result = select_impacted_tests(
        Path.cwd(), changed_files=args.changed_files or None, base_ref=args.base
    )
    print(json.dumps(result.to_dict(), indent=2))
    if args.run and result.selected_tests:
        cmd = [sys.executable, "-m", "pytest", "-q"]
        if result.xdist_available and len(result.selected_tests) >= 3:
            cmd.extend(["-n", "auto"])
        cmd.extend(result.selected_tests)
        return subprocess.run(cmd, env=build_tool_environment(), check=False).returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
