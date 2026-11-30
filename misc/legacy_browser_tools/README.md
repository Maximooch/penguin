# Legacy browser tools (archived)

`browser_tools.py` held `BrowserManager` and the `browser_navigate`,
`browser_interact` and `browser_screenshot` tools. `BrowserManager.initialize`
always returned False, so every call answered "Failed to initialize browser",
yet the tools were still offered to the model (SM-68). Moved here on
2026-11-30 and unregistered from `ToolManager`, the async dispatcher, the
ActionXML parser and the permission tables.

Browser work uses the browser-harness tools (`browser_open_tab` and related)
or the PyDoll tools (`pydoll_browser_*`).
