# Elastic Cores: Single-Agent Multi-Stream Concurrency Architecture & Findings

- **Date:** 2026-12-14
- **Status:** Experimental Prototype & Findings
- **Prototype Worktree / Branch:** `.worktrees/elastic-cores` (`exp/elastic-cores`)
- **Related Docs:** `Penguin Architecture` (Dec 3, 2026), `CWM_Architecture.md`, `SYSTEM_DESIGN.md`

---

## 1. Thesis: Breaking the Single-Threaded Turn Loop

Most coding agents still operate like a single-cycle CPU:

```text
think → emit tool call(s) → block until done → observe → repeat
```

Even when parallel tool calls are enabled, the agent's reasoning stream is completely frozen while tools execute, and most wall-clock time is spent waiting on I/O, builds, test suites, or sequential model round trips.

Rather than jumping straight to heavyweight multi-agent swarms (separate contexts communicating via lossy summaries), this experiment tests an **elastic multi-core model over a single agent body** (`1 → N → 1`):

- **Default to 1 thread (Primary Core):** Simple, linear turns pay zero multi-core overhead.
- **Scale up on demand (`1 → N`):** Ephemeral cores wake only when a real bottleneck occurs—mid-stream read fan-outs, stalling commands/tests, or high-APS motor bursts.
- **Scale back down immediately (`N → 1`):** Ephemeral cores park/reap as soon as the burst or stall ends.
- **Preserve KV-cache prefixes:** Each core keeps its own append-only linear provider transcript (`assistant(tool_use) → tool(tool_result)`) and synchronizes across cores via compact, versioned `BlackboardDelta` snapshots rather than mutating historical messages.

---

## 2. Implemented Architecture (`exp/elastic-cores`)

All prototype components were implemented cleanly inside `.worktrees/elastic-cores` with full backward compatibility (opt-in behind flags/factories):

### 2.1 Eager Mid-Stream Tool Dispatch
- **Files:** `penguin/llm/tool_call_accumulator.py`, `penguin/llm/runtime.py`
- Added `on_call_ready` to `ToolCallAccumulator`, firing once per newly closed tool call *while the provider stream is still open*.
- Added `EagerReadDispatcher` and wired `eager_prefetched` + `use_arbiter` (opt-in via `PENGUIN_ELASTIC_TOOLS=true`) into `execute_pending_tool_calls()`.
- `READ_ONLY` tool calls begin executing during streaming while final `ToolResult` replay preserves the exact order emitted by the model.

### 2.2 Single-Body Resource Arbiter
- **File:** `penguin/tools/arbiter.py`
- Classifies tools into three concurrency tiers:
  - `READ_ONLY`: unlimited concurrent readers across all active cores.
  - `SCOPED_WRITE`: per-normalized-file-path exclusive locks; disjoint file edits run concurrently while same-file edits serialize cleanly.
  - `EXCLUSIVE_BODY`: exclusive lock draining in-flight readers/writers (mutating shell/process/git ops).
- `execute_tool_calls_concurrent()` executes batches concurrently via `ResourceArbiter` while returning `list[ToolResult]` in exact input order, tracking peak concurrency, contention wait time, and write conflicts.

### 2.3 Multi-Core Stream Multiplexer
- **File:** `penguin/llm/stream_handler.py`
- Added `MultiStreamMux` alongside `AgentStreamingStateManager`. Manages concurrent `StreamingStateManager` lanes keyed by `(core_id, core_role)` for a single `agent_id`, tags emitted `StreamEvent`s, tracks peak active lanes, and reaps finalized ephemeral lanes on scale-down.

### 2.4 Elastic Core Scheduler, Shared Blackboard & Copy-on-Write Speculation
- **Files:** `penguin/core_runtime/elastic_cores.py`, `penguin/engine.py` (`Engine.create_elastic_scheduler`)
- **`SharedBlackboard`:** Monotonically versioned working memory (`facts`, `steering_notes`, bounded `events`) exposing `delta_since(revision) -> BlackboardDelta`.
- **`SpeculativePatchBuffer`:** Copy-on-write off-disk staging buffer for speculative branches—commits only when preconditions hold (e.g., passing verification), otherwise rolls back cleanly and accounts for wasted tokens.
- **`ElasticCoreScheduler`:** Orchestrates four core roles:
  1. `PRIMARY` (`core-0`): main streaming + tool loop with eager read dispatch.
  2. `WATCHDOG`: wakes on tool stalls past `stall_threshold_ms` to monitor live output and cancel doomed runs early.
  3. `SPECULATIVE`: wakes on slow verification stalls to draft the next step into `SpeculativePatchBuffer`.
  4. `EXECUTIVE`: wakes briefly after high-APS motor bursts to inspect the blackboard event tail, post a `SteeringNote`, and scale back down.

### 2.5 Live L0 + L1 OS Subprocess Watchdog
- **File:** `penguin/tools/process_watchdog.py`
- Wraps real OS subprocesses managed by `penguin/tools/process_runtime.py` (`ProcessRuntime`).
- **L0 Spinal Reflex (`L0FatalReflex`):** Microsecond deterministic pattern matching on live stdout/stderr (`ModuleNotFoundError`, `ImportError`, `SyntaxError`, `IndentationError`, `Segmentation fault`, `command not found`) — zero LLM cost.
- **L1 `DecisionProvider` seam:** Typed Jev/Clef-compatible decision interface (`DecisionResult(choice, confidence, tier, reason, latency_ms)`) invoked only on stalls when L0 is inconclusive; aborts the process group only when calibrated confidence meets threshold.

---

## 3. Experimental Results

All unit and integration tests pass (`22 passed` in `3.23s` across `tests/core_runtime/test_elastic_cores.py`, `tests/core_runtime/test_high_leverage_experiments.py`, and `tests/llm/test_tool_call_accumulator.py`).

### 3.1 Deterministic Scheduler Benchmarks (`scripts/bench_elastic_cores.py`)

| Experiment | Serial Baseline | Elastic Multi-Core | Key Result |
| :--- | :--- | :--- | :--- |
| **1. Multi-File Exploration** (5 read-only tools) | `368.4ms` (`13.6 APS`) | `206.9ms` (`24.2 APS`) | **1.78×** wall-clock, **4.84×** faster TTFA (`160.7ms → 33.2ms`) |
| **2a. Disjoint Refactor** (4 file edits) | `165.9ms` | `42.9ms` | **3.87×** speedup (peak 4 concurrent writes) |
| **2b. Same-File Conflict** (2 on `shared.py`, 2 disjoint) | `165.9ms` | `83.4ms` | **1.99×** speedup (1 conflict serialized safely, 0 races) |
| **3. Doomed Test + Watchdog Core** | `421.7ms` | `61.7ms` | **6.84×** speedup (scales `1 → 2 → 1`) |
| **4a. Speculative Draft (Pass / Hit)** | `202.5ms` | `121.3ms` | **1.67×** speedup, `0` wasted tokens |
| **4b. Speculative Draft (Fail / Miss)** | `202.6ms` | `201.9ms` | **1.00×** (no latency penalty, clean rollback, `220` wasted tokens) |
| **5. Full Session Elasticity Curve** | — | `202.0ms` (`19.8 APS`) | Core curve **`[1, 2, 1, 2, 3, 2, 1]`**, mean `1.9` cores, `0` KV invalidations |

### 3.2 Live Runtime & Real OS Subprocess Benchmarks (`scripts/bench_high_leverage.py`)

| Experiment | Baseline | Elastic / Watchdog | Key Result |
| :--- | :--- | :--- | :--- |
| **Live `llm/runtime` Eager Read Dispatch** (5 streamed reads) | `463.3ms` (`10.79 APS`, TTFA `155.5ms`) | `217.3ms` (`23.01 APS`, TTFA `31.5ms`) | **2.13×** wall-clock, **4.94×** faster TTFA, exact replay order preserved |
| **Real OS Subprocess — L0 Fatal Reflex** (`ModuleNotFoundError` + 1.5s hang) | `1548.8ms` | `40.3ms` | **38.45×** (`tier=L0`, `0` L1 calls, `0` tokens) |
| **Real OS Subprocess — L1 Retry Hang** (infinite retry loop, ~38.8ms Clef-Flash sim) | `1653.7ms` | `203.1ms` | **8.14×** (`tier=L1`, `1` L1 call, clean process-group kill) |

---

## 4. Post-Hoc Literature Comparison

A literature review conducted *after* local implementation and benchmarking showed strong convergence on primitives alongside four meaningful differentiators:

### Where Independent Design Converged with Research
- **Eager Mid-Stream Dispatch** ↔ **LLMCompiler** (UC Berkeley) streaming dispatch and **Speculative Programmatic Tool Calling (sPTC)**.
- **Side-Effect Gating & Speculative Rollback** ↔ **Speculative Actions** (ICLR), **PASTE** (*Act While Thinking*, ~48.5% latency reduction), and **SpecMem** (schema-level side-effect gates).
- **Fast/Slow Concurrent Streams** ↔ **Full-Duplex System 1 / System 2** architectures (currently concentrated in voice/conversational agents rather than coding agents).

### Where Elastic Cores Goes Beyond the Current Status Quo
1. **No upfront DAG required:** Compiler-style planners (LLMCompiler) require the model to emit a full dependency graph upfront, which breaks down in exploratory coding. Stall-triggered elastic cores need no upfront plan.
2. **Elastic (`1 → N → 1`) rather than permanently dual-process:** Avoids paying continuous dual-stream overhead on trivial turns.
3. **Mutating workspace concurrency:** Per-path RW-locks (`ResourceArbiter`) + copy-on-write patch staging (`SpeculativePatchBuffer`) extend concurrency beyond stateless/read-only APIs.
4. **Live-stdout Watchdog Core:** Aborting doomed long-running subprocesses mid-flight is rarely addressed in speculative-tool papers, yet yielded the largest real-world speedup (**8–38×**) with zero speculative token waste at L0.

---

## 5. Alignment with Penguin Architecture (Dec 3, 2026), PIE & Codemode

### 5.1 Vertical Tiers × Horizontal Cores
The Dec 3 `Penguin Architecture` roadmap (bio-inspired protocol, L0–L3 tiers, five contracts, Link + Penguin + PIE) and Elastic Cores form two orthogonal axes of one system:

- **Vertical axis (Tiers L0 → L3):** *Who* decides — L0 compiled reflexes (µs) → L1 decision models (Jev / Clef-Flash, ~40ms) → L2 Flash motor models → L3 Frontier / future diffusion-hybrid prefrontal models.
- **Horizontal axis (Elastic Cores `1 → N → 1`):** *How many concurrent streams* one agent/channel scales to on demand over one body and one prefix-shared KV state.

### 5.2 Key Reality Checks from Dec 3 Applied Here
1. **GIL on local Python reads (Dec 3 P0 finding):** Pure-Python local file reads take ~1–2ms and hold the GIL, so local read parallelism alone is not the main win. The real payoff is **fewer model round trips** (`parallel_tool_calls=True` from `tools/p0-parallel-read-waves`) plus overlapping **I/O-bound, subprocess, network, and remote PIE sandbox** tools with LLM streaming (`EagerReadDispatcher`).
2. **Amdahl's law (L3 + test runtime ≈ 75% of wall time):** Without diffusion yet, L3 thinking and test runtime dominate wall clock. Live L0+L1 `ProcessWatchdog` (and future L1 incremental test selection) directly attack this critical path.
3. **Ingestion > Generation (100:1 sensory gating):** At high APS, raw tool outputs flood prefill and CWM (`SYSTEM_OUTPUT`). Pairing the Dec 3 **output-as-handle (`read_ref`)** CWM plan with `SharedBlackboard` deltas provides the required sensory compression while keeping KV prefixes intact.
4. **Baseline + Burst Channels = Commercial Elastic Cores:** Always-on `$100` baseline channels + metered burst swarm compute mirror `1 → N → 1` core scaling directly at the billing/capacity layer.

### 5.3 Where Codemode Fits
**Codemode** (Cloudflare `@cloudflare/codemode` / Anthropic Programmatic Tool Calling—replacing large JSON tool catalogs with `search()` + `execute()` scripts inside an isolate) is the realization of **"program amplification (kinase cascade)"** and an evolution of P2's static JSON `tool_graph` into a Turing-complete script.

- **Best fit for Penguin:** Selectively as an **MCP / large external API gateway** (eliminating massive schema bloat and multi-turn fetch-filter-update loops) and later inside PIE's µs WASM/isolate executor fleet.
- **Respecting Dec 3 decisions:** Keep declarative `ToolSpec` + `ResourceArbiter` + `output-as-handle` for Penguin's core local coding tools rather than introducing a second Deno/Pyodide runtime for core RLM loops, preserving pre-execution approval UX and per-path locking.

---

## 6. Recommended Next Steps (P0 → P1 → P3 Bridge)

Respecting the Dec 3 gate (*build nothing past P2 before paying channel customers*):

1. **Combine with `tools/p0-parallel-read-waves` (P0/P1):** Pair `parallel_tool_calls=True` and read-only waves with `EagerReadDispatcher` and `ResourceArbiter` (enabling safe disjoint-file write concurrency in P1).
2. **Ship `L0FatalReflex` on `ProcessRuntime` (P0/P1):** Zero-cost, immediate speedup on doomed shell/test runs while keeping the `DecisionProvider` seam in place.
3. **Emit Trace v1 fields (Contract 4 / P2):** Record `(tier, queue_ms, exec_ms, confidence, outcome)` on every tool call and watchdog verdict so offline trace labeling (50–100 real Penguin traces) and offline **Clef-Flash** evaluation (P3) can measure the true L0/L1/L2/L3 step mix and escalation rate before investing in PIE.
