#!/usr/bin/env -S uv run --no-project
"""Set up the locked Penguin environment and optionally launch the CLI."""

import subprocess
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parent
    subprocess.run(["uv", "sync", "--locked"], cwd=root, check=True)
    if input("Launch Penguin now? (y/N): ").strip().lower() == "y":
        subprocess.run(["uv", "run", "--locked", "penguin"], cwd=root, check=True)


if __name__ == "__main__":
    main()
