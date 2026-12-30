"""Run the same gateway commands used by the Penguin CLI and user services."""

from penguin.daemon.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
