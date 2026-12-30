# API Client

The `APIClient` class provides a unified interface for interacting with various AI model APIs, handling both native provider-specific implementations and generic model access through OpenRouter and LiteLLM. With streaming support, advanced callback handling, and comprehensive message preprocessing.

## Architecture

The API client architecture v0.4.0 consists of:

1. **APIClient** - Main interface with enhanced streaming and callback handling
2. **Client Handlers** - Provider-specific implementations (native adapters or gateway classes)
3. **Message Processing** - Advanced preprocessing with system prompt injection
4. **Streaming Support** - Real-time callback handling with async/sync compatibility

```mermaid
classDiagram
    class APIClient {
        +ModelConfig model_config
        +client_handler
        +String system_prompt
        +set_system_prompt()
        +get_response()
        +count_tokens()
        +_prepare_messages_with_system_prompt()
        +_ensure_litellm_configured()
    }

    class ClientHandler {
        <<Interface>>
        +get_response()
        +count_tokens()
    }

    class NativeAdapter {
        +get_adapter()
        +create_message()
        +count_tokens()
        +create_completion()
    }

    class LiteLLMGateway {
        +get_response()
        +count_tokens()
        +_handle_streaming()
    }

    class OpenRouterGateway {
        +get_response()
        +count_tokens()
        +_handle_streaming()
    }

    class StreamingState {
        +active: bool
        +content: str
        +message_type: str
        +empty_response_count: int
    }

    APIClient --> ClientHandler : uses
    ClientHandler <|-- NativeAdapter : implements
    ClientHandler <|-- LiteLLMGateway : implements
    ClientHandler <|-- OpenRouterGateway : implements
    APIClient --> StreamingState : manages
```

## Provider Architecture

```mermaid
flowchart TD
    User([User]) --> APIClient[APIClient]

    APIClient --> ClientPreference{client_preference?}

    ClientPreference -->|native| NativeHandler[get_adapter]
    ClientPreference -->|litellm| LiteLLMGateway[LiteLLMGateway]
    ClientPreference -->|openrouter| OpenRouterGateway[OpenRouterGateway]

    NativeHandler --> FindAdapter{Adapter Available?}
    FindAdapter -->|Yes| NativeAdapter[Native Adapter]
    FindAdapter -->|No| LiteLLMGateway

    NativeAdapter --> Anthropic[Anthropic SDK]
    NativeAdapter --> OpenAI[OpenAI SDK]
    NativeAdapter --> MoreNative[Other Native SDKs]

    LiteLLMGateway --> LiteLLMCore[LiteLLM Core]
    LiteLLMCore --> AnthropicLL[Anthropic]
    LiteLLMCore --> OpenAILL[OpenAI]
    LiteLLMCore --> OllamaLL[Ollama]
    LiteLLMCore --> Azure[Azure OpenAI]
    LiteLLMCore --> Bedrock[AWS Bedrock]
    LiteLLMCore --> DeepseekLL[Deepseek]
    LiteLLMCore --> More[... and more]

    OpenRouterGateway --> OpenRouterAPI[OpenRouter API]

    classDef client fill:#f9f,stroke:#333,stroke-width:2px
    classDef gateway fill:#bbf,stroke:#333,stroke-width:1px
    classDef native fill:#ddf,stroke:#333,stroke-width:1px
    classDef external fill:#bfb,stroke:#333,stroke-width:1px

    class APIClient client
    class NativeHandler,FindAdapter,NativeAdapter,Anthropic,OpenAI,MoreNative native
    class LiteLLMGateway,OpenRouterGateway,LiteLLMCore gateway
    class AnthropicLL,OpenAILL,OllamaLL,Azure,Bedrock,DeepseekLL,More,OpenRouterAPI external
```

## Message Flow

```mermaid
sequenceDiagram
    participant Core as PenguinCore
    participant API as APIClient
    participant Handler as Client Handler
    participant LLM as LLM Service

    Core->>API: get_response(messages, stream=True, stream_callback)
    API->>API: _prepare_messages_with_system_prompt()
    API->>API: Auto-wrap callback for async compatibility

    alt Streaming Mode
        API->>Handler: get_response(streaming=True, callback=wrapped_callback)
        Handler->>LLM: Send request with streaming
        loop Streaming chunks
            LLM-->>Handler: Stream chunk
            Handler->>Handler: Process chunk
            Handler->>API: Invoke callback(chunk, message_type)
            API->>Core: Forward to external callback
        end
        Handler-->>API: Final accumulated response
    else Non-streaming Mode
        API->>Handler: get_response(streaming=False)
        Handler->>LLM: Send request
        LLM-->>Handler: Complete response
        Handler-->>API: Processed response
    end

    API->>API: Count tokens and log request details
    API-->>Core: Return final response
```

## Initialization

```python
def __init__(self, model_config: ModelConfig):
    """
    Initialize the APIClient.

    Args:
        model_config (ModelConfig): Configuration for the AI model.
    """
```

The client selects the configured provider through `ProviderRegistry`. Each
client and its handler share a private copy of the input `ModelConfig`.
Provider aliases, native model names and transport overrides are resolved on
that copy. You can reuse the input for another client without carrying over
the first client's proxy or credentials. Build a new client to apply changes
to the original configuration. Request-scoped overrides such as reasoning
effort and service tier belong on the request client's `model_config`.

## Key Methods

### Concurrent calls

Use `await client.get_response_result(messages, ...)` to receive an
`LLMCallResult` for one attempt. It carries the text, status, error, lifecycle,
finish reason, usage, reasoning and a snapshot of completed tool calls. This
value can cross a task boundary. Tool execution still drains the pending
queue once in the requesting task.

The compatibility `get_last_*` methods return the current task's most recent
attempt on that client or adapter. A parent awaiting a child task should read
the result returned by the child. A child cannot read or drain its parent's
pending tool calls.

A failed typed result has empty `text`, a structured `error` and a
`diagnostic_id`. Only the legacy `get_response` interface formats a user-facing
error string. Streaming callbacks can already have received a partial answer.
Use `streamed_assistant_chunks` and `tool_call_started` to distinguish such
attempts from failures before output. Cancellation raises `CancelledError`
after the provider releases its stream. The cancelled result remains available
to cleanup code on that task.

### Retry policy

`penguin.llm.runtime.call_with_retry` groups attempts made for a single
sampling step. Each lifecycle has its own `request_id`, a shared
`attempt_group_id`, a one-based `attempt`, and links to the previous
request and failure category. The runtime reports usage after each attempt.

OpenRouter, Anthropic, and run-scoped Link chat calls allow up to two
additional requests. Other providers allow one. A smaller
`EngineSettings.retry_attempts` lowers that limit, including zero.
Transient failures use exponential backoff starting at
`EngineSettings.backoff_seconds`. A valid server delay takes precedence.
Delays are capped at 60 seconds. Cancellation interrupts the wait.

The same limit covers all recovery paths. Retries use a buffered response.
Assistant output or the start of a tool call prevents replay, even if a
stream breaks before the tool arguments are complete. Link requires
evidence that a request failed before dispatch or was explicitly rejected.
An ambiguous disconnect never triggers another billed invocation.

A successful but empty response without tools can trigger one recovery
request. That request limits tool text to 2,048 characters per result
and 8,192 total, favoring recent results and preserving call IDs.
The stored conversation stays intact. A second empty response raises
`LLMEmptyResponseError` with a diagnostic ID and attempt count.

### OpenRouter requests

`OpenRouterGateway` accepts an optional caller-owned `httpx.AsyncClient`
through `http_client`. Both the SDK and direct reasoning requests use it.
Each `get_response` call on the gateway sends one generation request and
raises `LLMProviderError` on provider failure. Inspect `error.category`,
`error.status_code`, `error.retryable` and `error.retry_after_seconds` for
structured diagnostics. A credit or quota error is classified as `billing`.
Only a pre-generation reservation error reporting affordable tokens can
reduce this request's allowance. The engine tries that adjustment once,
reserving 64 tokens of headroom with a floor of 512 tokens when affordable.
A temporary in-flight budget limit with a valid retry delay uses backoff.
Other billing errors stop the step.

The gateway closes interrupted streams and drops their incomplete tool calls.
Connection, pool, and write waits default to ten seconds. Optional positive
`PENGUIN_OPENROUTER_STREAM_CHUNK_TIMEOUT_SECONDS` and
`PENGUIN_OPENROUTER_STREAM_TOTAL_TIMEOUT_SECONDS` settings bound idle time
and total streaming time. With neither set, the gateway leaves reads unbounded.
Keepalive comments do not reset the idle timer.

For native tool turns, the engine retains ordered OpenRouter reasoning details
in memory for that run. A subsequent request forwards them only with the same
client, model, agent, session and matching call group and results. Session
history and lifecycle diagnostics omit the opaque details.

### Enhanced Message Processing

```python
def _prepare_messages_with_system_prompt(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]
```

Injects system prompt at the beginning of message list while preserving other system messages (action results, iteration markers). Ensures system prompt is always in slot-0 position.

**Features:**
- Preserves action results and iteration markers
- Handles duplicate system prompt removal
- Maintains message order integrity

### Advanced Streaming with Callback Handling

```python
async def get_response(
    self,
    messages: List[Dict[str, Any]],
    max_output_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
    stream: Optional[bool] = None,
    stream_callback: Optional[Callable[[str], None]] = None,
    **kwargs: Any
) -> str
```

Unified interface for both streaming and non-streaming responses with enhanced callback handling.

**Parameters:**
- `messages`: List of message dictionaries (OpenAI format)
- `max_output_tokens`: Maximum tokens to generate in response
- `temperature`: Sampling temperature
- `stream`: Whether to use streaming mode
- `stream_callback`: Callback accepting `(chunk: str, message_type: str)`
- `**kwargs`: Additional parameters (reasoning config, etc.)

**Features:**
- Automatic callback wrapping for async/sync compatibility
- Enhanced logging with request IDs and token counting
- Typed outcome and usage reporting for the engine retry loop
- Comprehensive error handling and recovery

### Token Counting with Fallback Strategy

```python
def count_tokens(self, content: Union[str, List, Dict]) -> int
```

Counts tokens using provider-specific tokenizer with intelligent fallback strategy.

**Fallback Chain:**
1. Client handler's native token counter
2. LiteLLM generic counter for model
3. Rough character-based estimation (final fallback)

### System Prompt Management

```python
def set_system_prompt(self, prompt: str) -> None
```

Sets the system prompt with debug logging for length tracking.

### Performance Optimization

```python
def _ensure_litellm_configured(self) -> None
```

Lazy initialization of LiteLLM to avoid import-time overhead. Disables debugging and sets optimal defaults for production use.

## Multi-Provider Support

The `APIClient` supports multiple providers through adapter architecture:

1. **Native Adapters**: Direct SDK implementations for:
   - Anthropic (Claude models)
   - *OpenAI (GPT models) - Planned but not yet implemented*
   - More to come

2. **Generic Adapters** via LiteLLM:
   - OpenAI
   - Anthropic
   - Ollama
   - DeepSeek
   - Azure OpenAI
   - AWS Bedrock
   - And many more

The selection between native and generic adapters is controlled by the `use_native_adapter` flag in the model configuration.

## Provider-Specific Features

### Anthropic (Native Adapter)

```python
class AnthropicAdapter(BaseAdapter):
    # Direct implementation using Anthropic's SDK
```

- Native multi-modal support
- Streaming implementation
- Direct token counting
- Base64 image handling
- Vision support for Claude 3 models

### OpenAI (via LiteLLM)

```python
class OpenAIAdapter(ProviderAdapter):
    # Implementation for OpenAI through provider adapter
```

- Multi-modal content support
- Message formatting for OpenAI-specific features
- Support for OpenAI's message structure

### Ollama (via LiteLLM)

```python
class OllamaAdapter(ProviderAdapter):
    # Implementation for Ollama through provider adapter
```

- Local model support
- Basic message formatting

### DeepSeek (via LiteLLM)

```python
class DeepseekAdapter(ProviderAdapter):
    # Implementation for DeepSeek through provider adapter
```

- System message handling
- Role alternation enforcement

## Configuration

Configure the API client through `ModelConfig` with enhanced client preference system:

```python
@dataclass
class ModelConfig:
    model: str
    provider: str
    client_preference: str = "native"  # "native", "litellm", or "openrouter"
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    api_version: Optional[str] = None
    max_output_tokens: Optional[int] = None
    max_history_tokens: Optional[int] = None
    temperature: float = 0.7
    streaming_enabled: bool = True
    enable_token_counting: bool = True
    vision_enabled: bool = None
    reasoning_enabled: bool = False
    reasoning_effort: Optional[str] = None
    reasoning_max_tokens: Optional[int] = None
    reasoning_exclude: bool = False
```

**Client Preference Options:**
- `"native"`: Use direct provider SDK (e.g., Anthropic SDK)
- `"litellm"`: Use LiteLLM gateway for all providers
- `"openrouter"`: Use OpenRouter gateway with automatic model discovery

The client preference controls which handler implementation is used, with automatic fallback to LiteLLM if native adapter is unavailable.

## Usage Examples

### Basic Setup with Enhanced Streaming

```python
from penguin.llm.model_config import ModelConfig
from penguin.llm.api_client import APIClient

# Initialize with OpenRouter gateway for automatic model discovery
model_config = ModelConfig(
    model="openai/gpt-5",
    provider="openai",
    client_preference="openrouter",  # Automatic model specs fetching
    streaming_enabled=True
)

# Create client (automatically configures appropriate handler)
api_client = APIClient(model_config=model_config)
api_client.set_system_prompt("You are a helpful assistant.")
```

### Advanced Streaming with Enhanced Callbacks

```python
# Enhanced streaming callback with message type support
async def streaming_callback(chunk: str, message_type: str = "assistant"):
    if message_type == "reasoning":
        print(f"[REASONING] {chunk}", end="", flush=True)
    else:
        print(f"[RESPONSE] {chunk}", end="", flush=True)

messages = [
    {"role": "user", "content": "Explain quantum computing in simple terms"}
]

# Get streaming response with enhanced callback
response = await api_client.get_response(
    messages,
    stream=True,
    stream_callback=streaming_callback,
    max_output_tokens=1000,
    temperature=0.7
)

print(f"\n\nFinal response: {response}")
```

### Model Switching with Automatic Configuration

```python
# Switch to a different model at runtime
new_config = ModelConfig(
    model="anthropic/claude-sonnet-4",
    provider="anthropic",
    client_preference="openrouter"  # Will fetch latest specs automatically
)

new_api_client = APIClient(new_config)
# Automatically fetches context window, pricing, and capabilities from OpenRouter
```

### Enhanced Error Handling and Retry Logic

```python
try:
    response = await api_client.get_response(
        messages,
        stream=True,
        stream_callback=streaming_callback
    )

    # APIClient automatically handles:
    # - Empty response retries with streaming disabled
    # - Token counting and logging
    # - Async/sync callback compatibility
    # - Comprehensive error reporting

except Exception as e:
    print(f"Request failed: {e}")
    # APIClient provides detailed error context for debugging
```

### Multi-Modal Content with Vision Models

```python
# Encode image for vision models
base64_image = api_client.encode_image_to_base64("diagram.png")

vision_messages = [
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "Analyze this architecture diagram:"},
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/png;base64,{base64_image}"
                }
            }
        ]
    }
]

# Process normally - APIClient handles format conversion for each provider
response = await api_client.get_response(vision_messages)
```

## Performance Features

### Lazy Initialization
- LiteLLM is configured only on first use to avoid import overhead
- Client handlers are initialized during first API call
- Memory usage optimized for fast startup scenarios

### Enhanced Logging
- Request IDs for tracing API calls
- Token counting with automatic fallback
- Detailed error context and recovery information
- Performance metrics and timing data

### Error Recovery
- Bounded recovery for empty responses in the engine
- Graceful fallback between streaming and non-streaming modes
- Comprehensive error reporting with context

## Extension Points

To add a new provider:

1. **For Native Adapters**: Create a new implementation in `adapters/` directory implementing the handler interface
2. **For Gateway Adapters**: Extend `LiteLLMGateway` or `OpenRouterGateway` with provider-specific logic
3. **Register Client Handler**: Add to the client preference selection logic in `APIClient.__init__`
4. **Implement Required Methods**: `get_response()`, `count_tokens()`, and streaming support

The modular architecture allows easy integration of new providers while maintaining consistent interfaces across all implementations. 
