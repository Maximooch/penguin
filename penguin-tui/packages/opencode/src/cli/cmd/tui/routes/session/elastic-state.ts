export type ElasticCoreTier = "L0" | "L1" | "L2" | "L3"

export type ElasticCoreItem = {
  core_id: string
  tier: ElasticCoreTier
  activity: string
  status: "running" | "waiting" | "done" | "aborted"
  lock_class: string
  lock_scope: string
  elapsed_ms: number
  eager: boolean
  detail: string
}

export type ElasticBlackboardSignal = {
  key: string
  value_preview: string
  core_id: string
  tier?: string
  verified?: boolean
  revision: number
}

export type ElasticWave = {
  wave_id: string
  label: string
  active: boolean
  core_count: number
  peak_cores: number
  elapsed_ms: number
  speedup_est: number
  read_count: number
  write_count: number
  exclusive_count: number
  aborts: number
  blackboard_revision: number
  cores: ElasticCoreItem[]
  signals: ElasticBlackboardSignal[]
}

export type ElasticSessionState = {
  waves: ElasticWave[]
  arbiter: {
    read_count: number
    write_scopes: string[]
    exclusive_held: boolean
    active_cores: number
    peak_cores: number
  }
}

export const ELASTIC_EVENT_TYPES = new Set([
  "elastic.wave.started",
  "elastic.core.updated",
  "elastic.arbiter.state",
  "elastic.blackboard.updated",
  "elastic.patch.updated",
  "elastic.wave.completed",
])

export function emptyElasticSessionState(): ElasticSessionState {
  return {
    waves: [],
    arbiter: {
      read_count: 0,
      write_scopes: [],
      exclusive_held: false,
      active_cores: 0,
      peak_cores: 1,
    },
  }
}

function asNumber(value: unknown, fallback = 0): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback
}

function asString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback
}

function asTier(value: unknown): ElasticCoreTier {
  if (value === "L0" || value === "L1" || value === "L2" || value === "L3") return value
  return "L2"
}

function asStatus(value: unknown): ElasticCoreItem["status"] {
  if (value === "running" || value === "waiting" || value === "done" || value === "aborted") return value
  return "running"
}

function findOrCreateWave(state: ElasticSessionState, waveID: string, label = "Elastic Wave"): ElasticWave {
  const existing = state.waves.find((w) => w.wave_id === waveID)
  if (existing) return existing
  const created: ElasticWave = {
    wave_id: waveID,
    label,
    active: true,
    core_count: 1,
    peak_cores: 1,
    elapsed_ms: 0,
    speedup_est: 1,
    read_count: 0,
    write_count: 0,
    exclusive_count: 0,
    aborts: 0,
    blackboard_revision: 0,
    cores: [],
    signals: [],
  }
  state.waves.push(created)
  if (state.waves.length > 8) {
    state.waves.splice(0, state.waves.length - 8)
  }
  return created
}

export function applyElasticEvent(
  state: ElasticSessionState,
  eventType: string,
  props: Record<string, unknown>,
): void {
  const waveID = asString(props.wave_id, "wave_live")

  if (eventType === "elastic.wave.started") {
    const wave = findOrCreateWave(state, waveID, asString(props.label, "Elastic Wave"))
    wave.active = true
    wave.core_count = Math.max(1, asNumber(props.core_count, 1))
    wave.peak_cores = Math.max(wave.peak_cores, asNumber(props.peak_cores, wave.core_count))
    wave.elapsed_ms = asNumber(props.elapsed_ms, 0)
    return
  }

  if (eventType === "elastic.core.updated") {
    const wave = findOrCreateWave(state, waveID)
    const item: ElasticCoreItem = {
      core_id: asString(props.core_id, "C0"),
      tier: asTier(props.tier),
      activity: asString(props.activity, "tool"),
      status: asStatus(props.status),
      lock_class: asString(props.lock_class, "read_only"),
      lock_scope: asString(props.lock_scope, ""),
      elapsed_ms: asNumber(props.elapsed_ms, 0),
      eager: props.eager === true,
      detail: asString(props.detail, ""),
    }
    const idx = wave.cores.findIndex((c) => c.core_id === item.core_id)
    if (idx >= 0) {
      wave.cores[idx] = item
    }
    if (idx < 0) {
      wave.cores.push(item)
    }
    wave.core_count = Math.max(wave.core_count, wave.cores.length)
    wave.peak_cores = Math.max(wave.peak_cores, wave.cores.filter((c) => c.status === "running").length, 1)
    return
  }

  if (eventType === "elastic.arbiter.state") {
    const rawScopes = Array.isArray(props.write_scopes) ? props.write_scopes : []
    state.arbiter = {
      read_count: asNumber(props.read_count, 0),
      write_scopes: rawScopes.filter((s): s is string => typeof s === "string"),
      exclusive_held: props.exclusive_held === true,
      active_cores: asNumber(props.active_cores, 0),
      peak_cores: Math.max(1, asNumber(props.peak_cores, 1)),
    }
    return
  }

  if (eventType === "elastic.blackboard.updated") {
    const target = state.waves[state.waves.length - 1]
    if (!target) return
    const rev = asNumber(props.revision, target.blackboard_revision)
    target.blackboard_revision = Math.max(target.blackboard_revision, rev)
    const key = asString(props.key, "")
    if (!key) return
    const preview = asString(props.value_preview, "")
    const signal: ElasticBlackboardSignal = {
      key,
      value_preview: preview,
      core_id: asString(props.core_id, "C0"),
      tier: typeof props.tier === "string" ? props.tier : undefined,
      verified: typeof props.verified === "boolean" ? props.verified : undefined,
      revision: rev,
    }
    target.signals.push(signal)
    if (target.signals.length > 6) {
      target.signals.splice(0, target.signals.length - 6)
    }
    return
  }

  if (eventType === "elastic.wave.completed") {
    const wave = findOrCreateWave(state, waveID, asString(props.label, "Elastic Wave"))
    wave.active = false
    wave.core_count = Math.max(wave.cores.length, asNumber(props.core_count, 1))
    wave.peak_cores = Math.max(1, asNumber(props.peak_cores, wave.core_count))
    wave.elapsed_ms = asNumber(props.elapsed_ms, wave.elapsed_ms)
    wave.speedup_est = Math.max(1, asNumber(props.speedup_est, 1))
    wave.read_count = asNumber(props.read_count, 0)
    wave.write_count = asNumber(props.write_count, 0)
    wave.exclusive_count = asNumber(props.exclusive_count, 0)
    wave.aborts = asNumber(props.aborts, 0)
    wave.blackboard_revision = Math.max(wave.blackboard_revision, asNumber(props.blackboard_revision, 0))
    state.arbiter.active_cores = 0
    state.arbiter.read_count = 0
    state.arbiter.write_scopes = []
    state.arbiter.exclusive_held = false
  }
}
