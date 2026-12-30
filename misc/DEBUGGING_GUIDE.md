# Provider diagnostics

Start with the deterministic provider tests. They use fake responses and
exercise successful requests, malformed tool groups, interrupted streams,
usage accounting and retry decisions.

```powershell
uv run pytest -q tests/llm/openrouter_wire tests/llm/test_complete_tool_groups.py
```

## Check local settings

From the repository root, pass a model ID you have access to and supply
`OPENROUTER_API_KEY` in the launching environment.

```powershell
uv run python -m misc.debug_claude_sonnet --validate-config --model $env:PENGUIN_MODEL
```

The command checks the presence of a model and key without calling a
provider. The fields for verified key validity, model availability and
capabilities remain null. Running the command without a probe flag also
selects this local check.

## Explicit live probes

Live probes send fixed synthetic messages to OpenRouter and can incur
charges. They require `--live` and a specific probe flag.

| Flag | Requests |
| --- | --- |
| `--test-streaming` | One streamed response |
| `--test-tools` | One response following a synthetic tool exchange |
| `--run-full-test` | Four requests covering plain text, streaming, tool replay and a follow-up |

```powershell
uv run python -m misc.debug_claude_sonnet --model $env:PENGUIN_MODEL --test-streaming --live --verbose
```

Each request has a 64-token output limit. A model that needs more reasoning
tokens may reach that limit. The script never invokes a tool. It reports a
pass or failure and, with `--verbose`, chunk counts and finish reasons.
It does not print provider responses, reasoning, keys or raw exceptions.

## Inspect a conversation locally

```python
from penguin.llm.diagnostics import get_debugger

report = get_debugger().analyze_conversation_flow(conversation_messages)
```

The report contains message counts, role counts, missing or unmatched tool
result counts and positions of empty assistant replies. The legacy
`penguin.llm.debug_utils` import remains supported. The observer uses the
application's configured logging handlers and creates no debug files.
See the [provider adapter reference](../docs/docs/api_reference/provider_adapters.md)
for per-attempt status, usage and error fields.
