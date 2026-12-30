# Context Window Manager

Penguin builds a detached packet for each provider request. The context window
manager keeps messages by category and recency. Trimming affects only the
provider input. The source conversation remains available on disk.

## Message categories and priorities

The balanced preset reserves the following category shares after fixed
prompt and tool costs. See [context budgets](../configuration.md#context-budgets)
for the other presets.

| Category | Share | Retention |
| --- | ---: | --- |
| System | 10% | Always retain the operating instructions. |
| Context | 25% | Prefer deliberate attachments over automatic excerpts. |
| Dialogue | 60% | Keep the latest user message and favor recent exchanges. |
| Tool output | 5% | Bound older results and keep calls with their outputs. |

If the protected inputs cannot fit the model window, Penguin reports a
context-limit error. Optional images and older messages can be omitted from
the request.

## Project references

The Engine resolves project documents once per user turn. File references in
the packet include a relative source and line number. The selector never uses
tool output as a search query. It keeps the opening of an approved
`PENGUIN.md` or `AGENTS.md`, then ranks excerpts by matches in the document
name and text. The token budget includes the source label, framing and any
truncation marker.

The context configuration file can list up to 32 documents. It has a 64 KiB
limit. Automatic references accept UTF-8 text, Markdown, MDX, reStructuredText
and YAML up to 256 KiB per file. The selector considers up to 1,048,576
characters and 64 passages in a turn. Explicit attachments can also include
supported source files up to 2 MiB. They become part of the conversation.
Automatically selected passages stay in the request only.

Files must pass the current read policy and stay within configured roots.
Private runtime folders, hidden paths, links, devices, binary files and
out-of-root names are excluded. Workflow agents with isolated task context
cannot read the operator's workspace notes.

Default context discovery favors `architecture/`, `tasks/`, `rationale/`,
`process/` and `MEMORY.md`. Cached docs, journals, generated logs, session
dumps and archives stay out of broad discovery. To inspect historical
material, select the specific archive directory as a search root or attach a
known file. For example, `context/archive/plans/old-plan.md` is eligible for a
deliberate read if permissions allow it. [Configuration](../configuration.md#project-references)
explains how to change the retrieval mode or budget.

## History summaries

The [optional summary service](../configuration.md#optional-history-summaries)
runs before normal category and recency trimming. It is off by default. When
enabled, the Engine checks once at the start of a user turn. Later tool calls
in that turn use the same reference. Existing messages on disk never change.

The request leaves out the initial exchange and latest two user turns. It
contains eligible complete middle turns, the previous structured summary
when available, and bounded text previews of tool results. It excludes
native tool arguments, system instructions and manual context rows.
A private row, image, incomplete tool exchange or reused call identifier
can prevent selection. The `artifact_only` and `placeholder` output policies
exclude preview text.

The summary model receives no tools or current workspace prompt. The Engine
accepts a JSON record of user intent, work, decisions, files, failures and
evidence only if it meets the size and savings limits. It places the result
in a labeled, untrusted reference at the position of the first covered turn.
If the reference and protected exchanges cannot fit, the Engine returns to
normal selection using the original conversation.

A bounded, process-local cache lets the next turn update the reference.
Reuse requires the same caller, session, agent, model, provider endpoint,
prompt, project excerpts and tools. An edit to covered history invalidates
the entry. Closing the process clears the cache.

Each attempt uses a provider slot. The Engine includes reported usage in
the turn total even if the summary or main request fails. A scoped
`context.summary` event reports status, estimated before/after sizes and
usage. The event excludes dialogue and generated text. A separate visible
notice explains a billable attempt or fallback. A timeout, invalid response
or ineffective summary leaves the original messages available for normal
selection. Another attempt requires a new user turn and enough new messages.

## Trimming strategy

```mermaid
flowchart TD
    Input[Request with fixed overhead reserved] --> Check{Image limit exceeded?}
    Check -- Yes --> Images[Replace oldest excess images]
    Images --> Analyze[Measure total and category usage]
    Check -- No --> Analyze
    Analyze --> Budget{Over budget?}
    Budget -- Yes --> Trim[Remove older eligible messages by priority]
    Trim --> Groups[Keep native tool exchanges together]
    Budget -- No --> Groups
    Groups --> Fit{Protected inputs fit?}
    Fit -- Yes --> Packet[Send detached request]
    Fit -- No --> Error[Report context limit]
```

### Image handling

The newest configured number of image parts stay in the request. When the
limit is exceeded, older parts become text placeholders. This works across
several images within a single message. The original images remain in the
conversation. Category and total limits can still remove older messages.

## Initialization

A `ContextWindowManager` resolves `ContextPolicy` from its explicit `policy`
argument or the supplied configuration. The provider's model window, history
limit, policy ceiling and absolute target all constrain the request.
`for_request` creates a detached manager for the selected model and client.
The request reserves the fixed prompt and tool cost before allocating
message budgets.

An explicit token counter takes precedence over the client counter.
Diagnostics provide the fallback when no client counter is available.
Anthropic estimates input locally so that planning sends no token-count
requests. A zero or invalid count for nonempty content uses a local estimate.

### Clamp notices for subagents

A child with an isolated window and a `shared_context_window_max_tokens`
setting uses the smaller of its parent limit and the configured clamp.
A `cw_clamp_notice` in both conversations records `sub_agent`, `child_max`,
`parent_max` and `clamped`.

## Key methods

### Token Management

```python
@property
def total_budget(self) -> int
```

Gets the total token budget.

```python
@property
def available_tokens(self) -> int
```

Gets the number of available tokens.

```python
def get_budget(self, category: MessageCategory) -> TokenBudget
```

Gets the token budget for a specific category.

```python
def update_usage(self, category: MessageCategory, tokens: int) -> None
```

Updates token usage for a category.

```python
def reset_usage(self, category: Optional[MessageCategory] = None) -> None
```

Resets token usage for a category or all categories.

```python
def is_over_budget(self, category: Optional[MessageCategory] = None) -> bool
```

Checks if a category or the entire context is over budget.

### Session Processing

```python
def analyze_session(self, session: Session) -> Dict[str, Any]
```

Analyzes a session for token usage statistics and multimodal content.

```python
def trim_session(self, session: Session, preserve_recency: bool = True) -> Session
```

Trims session messages to fit within token budget.

```python
def process_session(self, session: Session) -> Session
```

Processes a session through token budgeting and trimming - main entry point for integration.

### Advanced Reporting and Analytics

```python
def get_token_usage(self) -> Dict[str, int]
```

The result includes the total, available and maximum input tokens,
`request_overhead`, `usage_percentage` and per-category counts. Total usage
includes reserved overhead. These are estimates for the current packet.
The provider reports actual billed usage separately.

```python
def format_token_usage(self) -> str
```

Returns human-readable token usage summary with category breakdowns.

```python
def format_token_usage_rich(self) -> str
```

Returns rich-formatted token usage with progress bars and color coding.

```python
def get_current_allocations(self) -> Dict[MessageCategory, float]
```

Returns current token allocations as percentages for monitoring.

```python
def get_usage(self, category: MessageCategory) -> int
```

Returns current token usage for a specific category.

## Advanced Usage Examples

### Basic Setup with Configuration

```python
from penguin.system.context_window import ContextWindowManager
from penguin.llm.model_config import ModelConfig

# Initialize with configuration
context_window = ContextWindowManager(
    model_config=model_config,
    api_client=api_client,
    config_obj=live_config  # Supports live config updates
)

# Automatic configuration resolution from multiple sources
print(f"Max tokens: {context_window.max_context_window_tokens}")
print(f"Available tokens: {context_window.available_tokens}")
```

### Comprehensive Session Analysis

```python
# Analyze session with multimodal content detection
stats = context_window.analyze_session(session)
print(f"Total tokens: {stats['total_tokens']}")
print(f"Images detected: {stats['image_count']}")
print(f"Tokens by category: {stats['per_category']}")
print(f"Over budget: {stats['over_budget']}")

# Detailed breakdown
for category, tokens in stats['per_category'].items():
    percentage = (tokens / stats['total_tokens']) * 100 if stats['total_tokens'] > 0 else 0
    print(f"  {category.name}: {tokens} tokens ({percentage:.1f}%)")
```

### Intelligent Session Processing

```python
# Process session with automatic trimming and optimization
original_token_count = context_window.analyze_session(session)['total_tokens']
trimmed_session = context_window.process_session(session)
final_token_count = context_window.analyze_session(trimmed_session)['total_tokens']

print(f"Original tokens: {original_token_count}")
print(f"Final tokens: {final_token_count}")
print(f"Reduction: {original_token_count - final_token_count} tokens")

# Session integrity preserved
print(f"Messages removed: {len(session.messages) - len(trimmed_session.messages)}")
print(f"SYSTEM messages preserved: {len([m for m in trimmed_session.messages if m.category.name == 'SYSTEM'])}")
```

### Real-time Token Monitoring

```python
# Monitor token usage in real-time
usage = context_window.get_token_usage()
print(context_window.format_token_usage())

# Rich formatting for CLI
if rich_available:
    print(context_window.format_token_usage_rich())

# Programmatic access
for category in MessageCategory:
    budget = context_window.get_budget(category)
    usage = context_window.get_usage(category)
    percentage = (usage / budget.max_category_tokens) * 100 if budget.max_category_tokens > 0 else 0
    print(f"{category.name}: {usage}/{budget.max_category_tokens} ({percentage:.1f}%)")
```

### Advanced Category Management

```python
# Update usage tracking manually
context_window.update_usage(MessageCategory.CONTEXT, 5000)

# Check if any category is over budget
for category in MessageCategory:
    if context_window.is_over_budget(category):
        print(f"Warning: {category.name} is over budget!")

# Reset usage tracking
context_window.reset_usage()  # Reset all
context_window.reset_usage(MessageCategory.DIALOG)  # Reset specific category
```

## Token budgets

The [configuration reference](../configuration.md#context-budgets) lists
the supported strategies and category shares. The estimates apply to each
request, so one caller's model override leaves the defaults unchanged.
