import { describe, expect, test } from "bun:test"
import {
  applyElasticEvent,
  emptyElasticSessionState,
} from "../src/cli/cmd/tui/routes/session/elastic-state"

describe("elastic-state reducer", () => {
  test("tracks 1 -> N -> 1 wave lifecycle, blackboard signals, and collapse", () => {
    const state = emptyElasticSessionState()

    applyElasticEvent(state, "elastic.wave.started", {
      wave_id: "w1",
      label: "Elastic Wave",
      core_count: 2,
      peak_cores: 2,
      elapsed_ms: 0,
    })
    expect(state.waves.length).toBe(1)
    expect(state.waves[0]?.active).toBe(true)

    applyElasticEvent(state, "elastic.core.updated", {
      wave_id: "w1",
      core_id: "C0",
      tier: "L1",
      activity: "read_file",
      status: "running",
      lock_class: "read_only",
      lock_scope: "runtime.py",
      elapsed_ms: 0,
      eager: true,
      detail: "runtime.py",
    })
    applyElasticEvent(state, "elastic.core.updated", {
      wave_id: "w1",
      core_id: "C1",
      tier: "L0",
      activity: "execute_command",
      status: "aborted",
      lock_class: "exclusive_body",
      lock_scope: "",
      elapsed_ms: 140,
      eager: false,
      detail: "ModuleNotFoundError",
    })
    applyElasticEvent(state, "elastic.blackboard.updated", {
      key: "file:runtime.py:read",
      value_preview: "read ok",
      core_id: "C0",
      tier: "L1",
      verified: true,
      revision: 3,
    })
    applyElasticEvent(state, "elastic.wave.completed", {
      wave_id: "w1",
      core_count: 2,
      peak_cores: 2,
      elapsed_ms: 180,
      speedup_est: 2.1,
      read_count: 1,
      write_count: 0,
      exclusive_count: 1,
      aborts: 1,
      blackboard_revision: 3,
    })

    const wave = state.waves[0]
    expect(wave?.active).toBe(false)
    expect(wave?.cores.length).toBe(2)
    expect(wave?.aborts).toBe(1)
    expect(wave?.speedup_est).toBe(2.1)
    expect(wave?.signals.length).toBe(1)
    expect(state.arbiter.active_cores).toBe(0)
  })
})
