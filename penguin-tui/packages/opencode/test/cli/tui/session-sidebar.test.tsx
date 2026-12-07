import { expect, test } from "bun:test"
import { testRender } from "@opentui/solid"
import { createEffect, createSignal } from "solid-js"
import { ArgsProvider } from "../../../src/cli/cmd/tui/context/args"
import { ExitProvider } from "../../../src/cli/cmd/tui/context/exit"
import { KVProvider } from "../../../src/cli/cmd/tui/context/kv"
import { RouteProvider } from "../../../src/cli/cmd/tui/context/route"
import { SDKProvider } from "../../../src/cli/cmd/tui/context/sdk"
import { SyncProvider, useSync } from "../../../src/cli/cmd/tui/context/sync"
import type { PenguinSession } from "../../../src/cli/cmd/tui/context/sync-bootstrap"
import { TerminalFocusProvider } from "../../../src/cli/cmd/tui/context/terminal-focus"
import { ThemeProvider } from "../../../src/cli/cmd/tui/context/theme"
import { Sidebar } from "../../../src/cli/cmd/tui/routes/session/sidebar"

const session: PenguinSession = {
  id: "first",
  slug: "first",
  title: "First session",
  projectID: "penguin",
  directory: "/tmp/project",
  version: "local",
  time: { created: 1, updated: 1 },
}

const next: PenguinSession = {
  ...session,
  id: "next",
  slug: "next",
  title: "Next session",
  goal: {
    id: "goal_1",
    objective: "Show the new goal",
    status: "active",
    revision: 1,
    token_budget: null,
    tokens_used: 0,
    time_used_seconds: 0,
    created_at: "2026-07-09T12:00:00Z",
    updated_at: "2026-07-09T12:00:00Z",
    active_run_id: null,
    active_run_owner: null,
    active_run_started_at: null,
    last_run_id: null,
    last_result: null,
    metadata: {},
  },
}

test("sidebar tolerates switching to a session before its record loads", async () => {
  const [id, select] = createSignal(session.id)
  const ready = Promise.withResolvers<ReturnType<typeof useSync>>()

  function Fixture() {
    const sync = useSync()
    createEffect(() => {
      if (sync.status === "complete") ready.resolve(sync)
    })
    return <Sidebar sessionID={id()} />
  }

  const { renderer, renderOnce, captureCharFrame } = await testRender(
    () => (
      <RouteProvider>
        <SDKProvider
          url="http://penguin.test"
          penguin
          events={{ on: () => () => {} }}
          fetch={Object.assign(async () => Response.json([]), { preconnect: () => {} })}
        >
          <ExitProvider>
            <ArgsProvider>
              <TerminalFocusProvider>
                <SyncProvider>
                  <KVProvider>
                    <ThemeProvider mode="dark">
                      <Fixture />
                    </ThemeProvider>
                  </KVProvider>
                </SyncProvider>
              </TerminalFocusProvider>
            </ArgsProvider>
          </ExitProvider>
        </SDKProvider>
      </RouteProvider>
    ),
    { width: 80, height: 30 },
  )
  try {
    const sync = await ready.promise
    sync.set("session", [session])
    await renderOnce()
    expect(captureCharFrame()).toContain(session.title)

    select(next.id)
    await renderOnce()
    expect(captureCharFrame()).not.toContain(session.title)

    sync.set("session", [session, next])
    await renderOnce()
    expect(captureCharFrame()).toContain(next.title)
    expect(captureCharFrame()).toContain("Show the new goal")
  } finally {
    renderer.destroy()
  }
})
