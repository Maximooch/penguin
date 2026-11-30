# Legacy Textual TUI (archived)

The Python Textual prototype of Penguin's terminal UI, moved here from
`penguin/cli/` on 2026-11-30. It is not packaged, not installed and not
tested. The supported TUI is `penguin-tui/` (OpenCode-based), launched by
`penguin` / `ptui`.

Removed with the move: the `penguin-tui-proto` console script, the
`legacy_tui` extra and the `textual` dependency. Imports such as
`penguin.cli.widgets` no longer resolve; to run it, restore the files to
`penguin/cli/` from git history and install `textual`.

Contents: `tui.py`, `tui_prototype_mock.py`, `layout_probe.py`, `widgets/`,
`tui.css`, `tui_commands.yml`, and its tests in `tests/` (kept out of pytest
collection by `conftest.py`).
