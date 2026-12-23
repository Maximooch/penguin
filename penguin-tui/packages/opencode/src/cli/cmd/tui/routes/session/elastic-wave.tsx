import { createMemo, createSignal, For, Show } from "solid-js"
import { SplitBorder } from "../../component/border"
import { useSync } from "../../context/sync"
import { useTheme } from "../../context/theme"
import type { ElasticCoreItem, ElasticWave } from "./elastic-state"

function lockTag(lockClass: string): string {
  if (lockClass === "read_only") return "R"
  if (lockClass === "scoped_write") return "W"
  return "X"
}

function formatDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function statusGlyph(status: ElasticCoreItem["status"]): string {
  if (status === "done") return "✓"
  if (status === "aborted") return "⚡"
  if (status === "waiting") return "◔"
  return "●"
}

function WaveRow(props: { wave: ElasticWave; defaultExpanded: boolean }) {
  const { theme } = useTheme()
  const [manualToggle, setManualToggle] = createSignal<boolean | undefined>(undefined)

  const expanded = createMemo(() => {
    const manual = manualToggle()
    if (manual !== undefined) return manual
    return props.wave.active || props.defaultExpanded
  })

  const lockSummary = createMemo(() => {
    const parts: string[] = []
    const r = props.wave.active
      ? props.wave.cores.filter((c) => c.lock_class === "read_only").length
      : props.wave.read_count
    const w = props.wave.active
      ? props.wave.cores.filter((c) => c.lock_class === "scoped_write").length
      : props.wave.write_count
    const x = props.wave.active
      ? props.wave.cores.filter((c) => c.lock_class === "exclusive_body").length
      : props.wave.exclusive_count
    if (r > 0) parts.push(`${r}R`)
    if (w > 0) parts.push(`${w}W`)
    if (x > 0) parts.push(`${x}X`)
    return parts.join(" ")
  })

  const coreColor = (item: ElasticCoreItem) => {
    if (item.status === "aborted") return theme.error
    if (item.status === "done") return theme.success
    if (item.status === "waiting") return theme.warning
    if (item.tier === "L0") return theme.success
    if (item.tier === "L3") return theme.accent
    return theme.primary
  }

  return (
    <box
      flexDirection="column"
      marginTop={1}
      paddingLeft={1}
      paddingRight={1}
      border={expanded() ? ["left"] : undefined}
      borderColor={props.wave.active ? theme.primary : theme.borderSubtle}
      customBorderChars={SplitBorder.customBorderChars}
    >
      <box
        flexDirection="row"
        gap={1}
        onMouseDown={() => setManualToggle((prev) => !(prev ?? expanded()))}
      >
        <text fg={props.wave.active ? theme.primary : theme.textMuted}>
          {expanded() ? "▾" : "▸"} ⚡
        </text>
        <text fg={props.wave.active ? theme.text : theme.textMuted}>
          {props.wave.active
            ? `Elastic Wave · ${props.wave.cores.filter((c) => c.status === "running").length}/${props.wave.core_count} cores active`
            : `Elastic Wave · ${props.wave.core_count} core${props.wave.core_count === 1 ? "" : "s"} · ${formatDuration(props.wave.elapsed_ms)}`}
        </text>
        <Show when={!props.wave.active && props.wave.speedup_est > 1.15}>
          <text fg={theme.success}>{`${props.wave.speedup_est.toFixed(1)}×`}</text>
        </Show>
        <Show when={lockSummary().length > 0}>
          <text fg={theme.textMuted}>{`· ${lockSummary()}`}</text>
        </Show>
        <Show when={props.wave.aborts > 0}>
          <text fg={theme.error}>{`· ${props.wave.aborts} abort${props.wave.aborts === 1 ? "" : "s"}`}</text>
        </Show>
        <Show when={props.wave.blackboard_revision > 0}>
          <text fg={theme.textMuted}>{`· bb#${props.wave.blackboard_revision}`}</text>
        </Show>
      </box>

      <Show when={expanded()}>
        <box flexDirection="column" paddingLeft={2} paddingTop={0} gap={0}>
          <For each={props.wave.cores}>
            {(core) => (
              <box flexDirection="row" gap={1}>
                <text fg={coreColor(core)} flexShrink={0}>
                  {statusGlyph(core.status)}
                </text>
                <text fg={theme.textMuted} flexShrink={0}>
                  {`${core.core_id} [${core.tier}·${lockTag(core.lock_class)}${core.eager ? "·eager" : ""}]`}
                </text>
                <text fg={theme.text} flexShrink={0}>
                  {core.activity}
                </text>
                <Show when={core.detail.length > 0}>
                  <text fg={theme.textMuted}>{core.detail}</text>
                </Show>
                <Show when={core.elapsed_ms > 0}>
                  <text fg={theme.textMuted} flexShrink={0}>
                    {formatDuration(core.elapsed_ms)}
                  </text>
                </Show>
              </box>
            )}
          </For>
          <Show when={props.wave.signals.length > 0}>
            <box flexDirection="row" gap={1} paddingTop={0}>
              <text fg={theme.accent} flexShrink={0}>
                BB
              </text>
              <text fg={theme.textMuted}>
                {props.wave.signals
                  .slice(-2)
                  .map((s) => `${s.key}${s.verified ? "✓" : ""}`)
                  .join(" · ")}
              </text>
            </box>
          </Show>
        </box>
      </Show>
    </box>
  )
}

export function ElasticWaveInline(props: { sessionID: string }) {
  const sync = useSync()

  const latestWaves = createMemo(() => {
    const state = sync.data.elastic[props.sessionID]
    if (!state || state.waves.length === 0) return []
    const active = state.waves.filter((w) => w.active)
    if (active.length > 0) return active
    return state.waves.slice(-1)
  })

  return (
    <Show when={latestWaves().length > 0}>
      <box flexDirection="column" paddingLeft={2} paddingRight={2}>
        <For each={latestWaves()}>
          {(wave) => <WaveRow wave={wave} defaultExpanded={wave.active} />}
        </For>
      </box>
    </Show>
  )
}
