"""Module entry for the headless Penguin CLI."""

from penguin.cli.entrypoint import main_cli

if __name__ == "__main__":
    raise SystemExit(main_cli())
