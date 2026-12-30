# Provider adapters

Use `penguin.llm.APIClient` for model requests. It owns a private copy of
`ModelConfig` and delegates transport selection to `ProviderRegistry`.
Configure the [model and credentials](../configuration.md#model-provider-configuration)
before creating a client. For a full agent turn with tools, permissions,
conversation storage and retries, use the [Python API](../usage/python_api_reference.md).

## Adapter selection

| `client_preference` | Selection | Transport |
| --- | --- | --- |
| `native` | `openai` or `openai_compatible` | OpenAI adapter with model-specific Chat Completions or Responses options |
| `native` | `anthropic` | Anthropic Messages |
| `native` | `modal` | A [dedicated Endpoint or shared Model API](../configuration.md#modal-endpoints-and-model-apis) |
| `native` | `runinfra` | Chat Completions at the RunInfra gateway |
| `native` | `ollama`, `ollama_cloud` or `local` | The [selected local or trusted remote server](../configuration.md#local-inference) |
| `openrouter` | `OpenRouterGateway` | Chat Completions with OpenRouter reasoning fields and usage recovery |
| `litellm` | `LiteLLMGateway` | Optional LiteLLM integration |
| `link` | `LinkProvider` | Link-managed inference with a request-scoped `LinkInferenceContext` |

Invalid selections fail during initialization. The registry resolves only
the requested adapter. Install the optional `llm_litellm` extra if you
choose LiteLLM.

## Request and response handling

`await client.prepare_request(messages)` prepares the provider request
without sending a completion. Treat the result as private. The body can
contain prompts and tool output, and the headers may include credentials.
When inspecting it locally, prefer the route, protocol and diagnostics.
The serialized header view masks known credentials.

```python
from penguin.llm import APIClient, ModelConfig


async def inspect_route(config: ModelConfig) -> dict[str, str]:
    client = APIClient(config)
    request = await client.prepare_request(
        [{"role": "user", "content": "Reply briefly."}]
    )
    return {"provider": request.provider, "protocol": request.protocol}
```

For one provider attempt, `await client.get_response_result(messages)`
returns an `LLMCallResult`. This call can incur provider charges. Check
`result.succeeded` before consuming `text` or `tool_calls`. The result also
carries the finish reason, usage, per-attempt lifecycle and any typed error.
Use that object across task boundaries. Compatibility methods such as
`get_last_usage()` read only the calling task's latest attempt.

The Engine schedules retries and executes tools. A complete group of
Anthropic or Chat Completions tool calls must pass validation before the
first eager read can begin. Calls keep their provider order and IDs. In
history, a tool result belongs to its exact call ID. A clipped call or a
provider error cannot become a runnable group.

## Chat Completions transports

`penguin.llm.adapters.openai_chat_completions.OpenAIChatCompletionsAdapter`
handles conversation formatting, vision data, SDK and direct HTTP streams,
usage, tool assembly, cancellation and terminal-state checks. Each concrete
adapter chooses its own endpoint, credentials and reasoning fields.

* OpenRouter owns attribution headers and reasoning-detail replay. When a direct
  stream stops early for an action, `openrouter_generation` can read its usage
  receipt from the same endpoint. The lookup allows up to two GET requests,
  each with a 250 ms deadline and a 64 KiB response limit. Redirects are
  disabled. A missing receipt leaves usage unknown and never triggers a second
  completion or repeats a tool call.
* Modal binds its Proxy Token to the selected service. Shared Model APIs
  also bind the selected hostname and region.
* RunInfra accepts `RUNINFRA_GATEWAY_KEY` at its default endpoint. To send
  requests to a custom HTTPS endpoint, construct `RunInfraAdapter` with
  an explicit `api_key` for that endpoint. Ambient credentials cannot
  authorize a custom destination.

Both Modal and RunInfra use their own SDK request headers and reject
redirects. Set `PENGUIN_<PROVIDER>_STREAM_CHUNK_TIMEOUT_SECONDS` or
`PENGUIN_<PROVIDER>_STREAM_TOTAL_TIMEOUT_SECONDS` for an explicit streaming
watchdog. Replace `<PROVIDER>` with `OPENROUTER`, `MODAL` or `RUNINFRA`.

## Compatibility imports

| Older path | Current import |
| --- | --- |
| `penguin.llm.openrouter_gateway.OpenRouterGateway` | `penguin.llm.adapters.openrouter.OpenRouterGateway` |
| `penguin.llm.litellm_gateway.LiteLLMGateway` | `penguin.llm.adapters.litellm.LiteLLMGateway` |
| `penguin.llm.debug_utils.get_debugger` | `penguin.llm.diagnostics.get_debugger` |

The older paths still export the same objects. The diagnostic observer
reports counts and lifecycle events using configured logging handlers. It
creates no files and makes no requests. A local configuration check cannot
prove that a provider accepts an API key or serves a model.

`penguin.llm.client.LLMClient` remains available for existing integrations.
It delegates chat requests to `APIClient`. Generic gateway URLs and legacy
Link headers cannot authorize Link execution. See
[Run-scoped Link inference](../api/link-runtime-inference.md) for the
service-only authorization and settlement requirements. The unused
`penguin.llm.openai_assistant` module has been removed. Use the native
OpenAI adapter with `use_responses_api` for Responses requests.
