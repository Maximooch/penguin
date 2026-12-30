# Recommended models

This page is generated from `recommended-models.yml`. Choose a route
your account can access. These examples are optional.
Penguin reads your own settings at startup. It never loads this catalog
automatically or creates the agents shown below.

The provider pages were checked on 2026-12-30 UTC. They document
model IDs. Access, retention, prices and availability depend on your account
and may change. The suggested roles and reply limits are Penguin examples.
They have been checked offline for configuration compatibility. Live quality
and cost have not been benchmarked.

## Choose a route

| Profile | Model ID and source | Billing provider | Use | Reply cap |
| --- | --- | --- | --- | ---: |
| `router-sonnet` | [`anthropic/claude-sonnet-5.6`](https://openrouter.ai/anthropic/claude-sonnet-5.6) | openrouter | Code changes | 8,192 |
| `router-haiku` | [`anthropic/claude-haiku-5.5`](https://openrouter.ai/anthropic/claude-haiku-5.5) | openrouter | Focused research | 4,096 |
| `router-gpt` | [`openai/gpt-5.5`](https://openrouter.ai/openai/gpt-5.5) | openrouter | Code changes | 8,192 |
| `anthropic-sonnet` | [`claude-sonnet-5-6`](https://platform.claude.com/docs/en/models/sonnet-5-6/overview) | anthropic | Code changes | 8,192 |
| `anthropic-haiku` | [`claude-haiku-5-5`](https://platform.claude.com/docs/en/models/haiku-5-5/overview) | anthropic | Focused research | 4,096 |
| `openai-gpt` | [`gpt-5.5`](https://developers.openai.com/api/docs/models/gpt-5.5) | openai | Code changes | 8,192 |
| `openai-mini` | [`gpt-5.4-mini`](https://developers.openai.com/api/docs/models/gpt-5.4-mini) | openai | Focused research | 4,096 |

Native OpenAI and Anthropic routes use provider-local IDs. OpenRouter
uses namespaced IDs and routes the input to upstream providers. Review
each model in a team before sending project data.

Set credentials in [setup](./getting_started.md). For API keys,
choose `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `OPENROUTER_API_KEY`
for the selected provider. Keep secrets outside the catalog and examples.

## Single model

Merge one fragment into your [user configuration](./configuration.md).
Check for environment overrides and a matching `model_configs` entry
if Penguin selects a different route or reply cap.

### router-sonnet

```yaml
model:
  default: anthropic/claude-sonnet-5.6
  provider: openrouter
  client_preference: openrouter
  max_output_tokens: 8192
```

### router-haiku

```yaml
model:
  default: anthropic/claude-haiku-5.5
  provider: openrouter
  client_preference: openrouter
  max_output_tokens: 4096
```

### router-gpt

```yaml
model:
  default: openai/gpt-5.5
  provider: openrouter
  client_preference: openrouter
  max_output_tokens: 8192
```

### anthropic-sonnet

```yaml
model:
  default: claude-sonnet-5-6
  provider: anthropic
  client_preference: native
  max_output_tokens: 8192
```

### anthropic-haiku

```yaml
model:
  default: claude-haiku-5-5
  provider: anthropic
  client_preference: native
  max_output_tokens: 4096
```

### openai-gpt

```yaml
model:
  default: gpt-5.5
  provider: openai
  client_preference: native
  max_output_tokens: 8192
```

### openai-mini

```yaml
model:
  default: gpt-5.4-mini
  provider: openai
  client_preference: native
  max_output_tokens: 4096
```

## Multi-agent teams

Each team configures the main model and two read-only personas.
The persona's `model.id` points to a complete entry in `model_configs`.
This keeps the provider and reply budget explicit. Reply limits apply
to individual generations. They do not cap the total cost of a task.
Merge only one team and review any existing personas with the same names.

### router-team

```yaml
model:
  default: anthropic/claude-sonnet-5.6
  provider: openrouter
  client_preference: openrouter
  max_output_tokens: 8192
model_configs:
  anthropic/claude-sonnet-5.6:
    provider: openrouter
    client_preference: openrouter
    max_output_tokens: 8192
  anthropic/claude-haiku-5.5:
    provider: openrouter
    client_preference: openrouter
    max_output_tokens: 4096
agents:
  researcher:
    description: Find relevant evidence and report the file paths.
    model:
      id: anthropic/claude-haiku-5.5
    default_tools:
    - read_file
    - grep_search
    permissions:
      mode: read_only
  reviewer:
    description: Review the proposed change and report concrete issues.
    model:
      id: anthropic/claude-sonnet-5.6
    default_tools:
    - read_file
    - grep_search
    permissions:
      mode: read_only
```

### anthropic-team

```yaml
model:
  default: claude-sonnet-5-6
  provider: anthropic
  client_preference: native
  max_output_tokens: 8192
model_configs:
  claude-sonnet-5-6:
    provider: anthropic
    client_preference: native
    max_output_tokens: 8192
  claude-haiku-5-5:
    provider: anthropic
    client_preference: native
    max_output_tokens: 4096
agents:
  researcher:
    description: Find relevant evidence and report the file paths.
    model:
      id: claude-haiku-5-5
    default_tools:
    - read_file
    - grep_search
    permissions:
      mode: read_only
  reviewer:
    description: Review the proposed change and report concrete issues.
    model:
      id: claude-sonnet-5-6
    default_tools:
    - read_file
    - grep_search
    permissions:
      mode: read_only
```

### openai-team

```yaml
model:
  default: gpt-5.5
  provider: openai
  client_preference: native
  max_output_tokens: 8192
model_configs:
  gpt-5.5:
    provider: openai
    client_preference: native
    max_output_tokens: 8192
  gpt-5.4-mini:
    provider: openai
    client_preference: native
    max_output_tokens: 4096
agents:
  researcher:
    description: Find relevant evidence and report the file paths.
    model:
      id: gpt-5.4-mini
    default_tools:
    - read_file
    - grep_search
    permissions:
      mode: read_only
  reviewer:
    description: Review the proposed change and report concrete issues.
    model:
      id: gpt-5.5
    default_tools:
    - read_file
    - grep_search
    permissions:
      mode: read_only
```

## Subagents

After loading a team, use the named personas when creating children.
In a running integration with a configured `core`, the following creates
two children with separate sessions and context windows.

```python
for name in ("researcher", "reviewer"):
    core.create_sub_agent(
        name,
        parent_agent_id="default",
        persona=name,
        share_session=False,
        share_context_window=False,
        context_policy="task",
    )
```

Creation does not submit a model request. Give each child its own task
and the specific files or evidence it needs. The parent must permit the
requested operations. See [subagents](./advanced/sub_agents.md).

## Maintaining the catalog

Edit `recommended-models.yml` at the repository root. Verify the IDs
against the linked provider pages and update `reviewed_on`. From the same
directory, use the offline generator to print a fragment, export the
versioned public JSON, regenerate this page or check for drift.

```bash
uv run scripts/recommended_models.py --config router-team
uv run scripts/recommended_models.py --json
uv run scripts/recommended_models.py --write
uv run scripts/recommended_models.py --check
```
