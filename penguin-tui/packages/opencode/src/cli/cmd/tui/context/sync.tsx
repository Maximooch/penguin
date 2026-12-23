import type {
  Message,
  Agent,
  Provider,
  Session,
  Part,
  Config,
  Todo,
  Command,
  PermissionRequest,
  QuestionRequest,
  LspStatus,
  McpStatus,
  McpResource,
  FormatterStatus,
  SessionStatus,
  ProviderListResponse,
  ProviderAuthMethod,
  VcsInfo,
} from "@opencode-ai/sdk/v2"
import { createStore, produce, reconcile } from "solid-js/store"
import { useSDK } from "@tui/context/sdk"
import { Binary } from "@opencode-ai/util/binary"
import { createSimpleContext } from "./helper"
import type { Snapshot } from "@/snapshot"
import { useExit } from "./exit"
import { useArgs } from "./args"
import { useRoute } from "./route"
import { useTerminalFocus } from "./terminal-focus"
import { batch, createEffect, on, onCleanup, onMount } from "solid-js"
import { Log } from "@/util/log"
import { iife } from "@/util/iife"
import type { Path } from "@opencode-ai/sdk"
import { hydrateSessionSnapshot, mergeHydratedMessages, upsertPenguinMessage } from "./session-hydration"
import {
  applyElasticEvent,
  ELASTIC_EVENT_TYPES,
  emptyElasticSessionState,
  type ElasticSessionState,
} from "../routes/session/elastic-state"
import {
  createPenguinBootstrapFallback,
  fetchBootstrapJson,
  hasSparsePenguinProviderCatalog,
  mapPenguinBootstrap,
  parsePenguinUsage,
  type PenguinSession,
  type SessionUsage,
} from "./sync-bootstrap"
import {
  extractSyncEventDirectory,
  extractSyncEventSessionID,
  normalizeSyncDirectory,
  shouldIgnorePenguinScopedEvent,
} from "./sync-scope"
import { applySessionListEvent } from "./sync-session-events"
import { createPenguinSessionUsageUrl } from "./sync-session-usage"
import { normalizeSessionDiff } from "./session-diff"
import { upsertSessionRecord } from "../util/session-family"
import { profileStartup } from "../util/startup-profile"
import { DEFAULT_NOTIFICATION_POLICY, type NotificationPolicy } from "../notification-policy"
import { notificationEventKey, notifyForSyncEvent, notifyForProgramStatus } from "../notification-runtime"

export const { use: useSync, provider: SyncProvider } = createSimpleContext({
  name: "Sync",
  init: () => {
    const sdk = useSDK()
    const route = useRoute()
    const terminalFocus = useTerminalFocus()
    const initialPenguinState = sdk.penguin
      ? createPenguinBootstrapFallback({
          baseUrl: sdk.url,
          directory: sdk.directory || process.cwd(),
        })
      : undefined
    const [store, setStore] = createStore<{
      status: "loading" | "partial" | "complete"
      provider: Provider[]
      provider_default: Record<string, string>
      provider_next: ProviderListResponse
      provider_auth: Record<string, ProviderAuthMethod[]>
      agent: Agent[]
      command: Command[]
      permission: {
        [sessionID: string]: PermissionRequest[]
      }
      question: {
        [sessionID: string]: QuestionRequest[]
      }
      config: Config
      session: PenguinSession[]
      session_status: {
        [sessionID: string]: SessionStatus
      }
      session_usage: {
        [sessionID: string]: SessionUsage
      }
      session_diff: {
        [sessionID: string]: Snapshot.FileDiff[]
      }
      todo: {
        [sessionID: string]: Todo[]
      }
      message: {
        [sessionID: string]: Message[]
      }
      part: {
        [messageID: string]: Part[]
      }
      elastic: {
        [sessionID: string]: ElasticSessionState
      }
      lsp: LspStatus[]
      mcp: {
        [key: string]: McpStatus
      }
      mcp_resource: {
        [key: string]: McpResource
      }
      formatter: FormatterStatus[]
      vcs: VcsInfo | undefined
      path: Path
      notification_policy: NotificationPolicy
    }>({
      provider_next: {
        all: initialPenguinState?.provider_next.all ?? [],
        default: initialPenguinState?.provider_next.default ?? {},
        connected: initialPenguinState?.provider_next.connected ?? [],
      },
      provider_auth: initialPenguinState?.provider_auth ?? {},
      config: initialPenguinState?.config ?? {},
      status: sdk.penguin ? "partial" : "loading",
      agent: initialPenguinState?.agent ?? [],
      permission: {},
      question: {},
      command: initialPenguinState?.command ?? [],
      provider: initialPenguinState?.provider ?? [],
      provider_default: initialPenguinState?.provider_default ?? {},
      session: initialPenguinState?.session ?? [],
      session_status: initialPenguinState?.session_status ?? {},
      session_usage: initialPenguinState?.session_usage ?? {},
      session_diff: {},
      todo: {},
      message: {},
      part: {},
      elastic: {},
      lsp: [],
      mcp: {},
      mcp_resource: {},
      formatter: [],
      vcs: undefined,
      path: initialPenguinState?.path ?? { state: "", config: "", worktree: "", directory: "" },
      notification_policy: initialPenguinState?.notification_policy ?? DEFAULT_NOTIFICATION_POLICY,
    })
    const fullSyncedSessions = new Set<string>()
    const providerCatalogRefreshTimers = new Set<ReturnType<typeof setTimeout>>()
    const notifiedEventKeys = new Set<string>()

    const syncProgramStatus = () => {
      if (!sdk.penguin) return
      const sessionID = route.data.type === "session" ? route.data.sessionID : undefined
      const messages = sessionID ? (store.message[sessionID] ?? []) : []
      const assistant = messages.findLast((message) => message.role === "assistant")
      sdk.programStatus.update({
        sessionID,
        errorID: assistant?.role === "assistant" && assistant.error ? assistant.id : undefined,
        busy: !!sessionID && !!store.session_status[sessionID] && store.session_status[sessionID].type !== "idle",
        permission: !!sessionID && !!store.permission[sessionID]?.length,
        question: !!sessionID && !!store.question[sessionID]?.length,
        connection: sdk.stream.status,
      })
    }
    createEffect(syncProgramStatus)
    createEffect(
      on(
        () => sdk.programState,
        (report) => {
          if (!sdk.penguin || route.data.type !== "session") return
          if (terminalFocus.supported && terminalFocus.focused) return
          const latest = store.message[route.data.sessionID]?.at(-1)
          notifyForProgramStatus(report, route.data.sessionID, store.notification_policy, {
            responseParts: latest?.role === "assistant" ? store.part[latest.id] : undefined,
            write: (text) => process.stdout.write(text),
            log: (payload) => Log.Default.info("penguin notification", payload),
          })
        },
        { defer: true },
      ),
    )

    const resolveDirectory = (sessionID?: string) => {
      if (sessionID) {
        const session = store.session.find((item) => item.id === sessionID)
        if (session?.directory) return session.directory
      }
      if (store.path.directory) return store.path.directory
      if (sdk.directory) return sdk.directory
      return process.cwd()
    }

    const appDirectory = () => normalizeSyncDirectory(resolveDirectory())

    const sessionDirectory = (sessionID?: string) => {
      if (!sessionID) return undefined
      const session = store.session.find((item) => item.id === sessionID)
      return normalizeSyncDirectory(session?.directory)
    }

    const usageRefreshInFlight = new Set<string>()
    const usageRefreshAt = new Map<string, number>()

    const refreshSessionUsage = (sessionID: string) => {
      if (!sdk.penguin || !sessionID) return
      const baseDir = appDirectory()
      const sessionDir = sessionDirectory(sessionID)
      if (sessionDir && baseDir && sessionDir !== baseDir) return
      if (!store.session.some((item) => item.id === sessionID)) return
      const now = Date.now()
      const last = usageRefreshAt.get(sessionID) ?? 0
      if (usageRefreshInFlight.has(sessionID) || now - last < 400) return
      usageRefreshInFlight.add(sessionID)
      usageRefreshAt.set(sessionID, now)
      const url = createPenguinSessionUsageUrl(sdk.url, sessionID)
      sdk
        .fetch(url)
        .then((res) => (res.ok ? res.json() : undefined))
        .then((data) => {
          const usage = parsePenguinUsage(data)
          if (!usage) return
          setStore("session_usage", sessionID, reconcile(usage))
        })
        .catch(() => undefined)
        .finally(() => {
          usageRefreshInFlight.delete(sessionID)
        })
    }

    const refreshPenguinProviderCatalog = async (reason: string) => {
      if (!sdk.penguin) return
      const start = Date.now()
      const directory = store.path.directory || sdk.directory || process.cwd()
      try {
        const [providersData, providerListData, providerAuthData] = await Promise.all([
          fetchBootstrapJson({
            fetch: sdk.fetch,
            path: new URL("/config/providers", sdk.url),
            endpoint: "/config/providers",
            fallback: undefined,
          }),
          fetchBootstrapJson({
            fetch: sdk.fetch,
            path: new URL("/provider", sdk.url),
            endpoint: "/provider",
            fallback: undefined,
          }),
          fetchBootstrapJson({
            fetch: sdk.fetch,
            path: new URL("/provider/auth", sdk.url),
            endpoint: "/provider/auth",
            fallback: undefined,
          }),
        ])
        const state = mapPenguinBootstrap({
          baseUrl: sdk.url,
          configData: store.config,
          directory,
          providerAuthData,
          providerListData,
          providersData,
          roster: [],
          sessions: [],
        })
        batch(() => {
          setStore("provider", reconcile(state.provider))
          setStore("provider_default", reconcile(state.provider_default))
          setStore("provider_next", reconcile(state.provider_next))
          setStore("provider_auth", reconcile(state.provider_auth))
        })
        profileStartup("sync.bootstrap.provider_catalog_refresh.done", {
          duration_ms: Date.now() - start,
          reason,
          providers: state.provider.length,
          models: state.provider.reduce((total, provider) => total + Object.keys(provider.models ?? {}).length, 0),
        })
      } catch (error) {
        profileStartup("sync.bootstrap.provider_catalog_refresh.error", {
          duration_ms: Date.now() - start,
          reason,
          error: error instanceof Error ? error.message : String(error),
        })
      }
    }

    const schedulePenguinProviderCatalogRefresh = (reason: string) => {
      if (!sdk.penguin) return
      if (!hasSparsePenguinProviderCatalog(store.provider)) return

      for (const delay of [1000, 3000, 7000]) {
        const timer = setTimeout(() => {
          providerCatalogRefreshTimers.delete(timer)
          if (!hasSparsePenguinProviderCatalog(store.provider)) return
          void refreshPenguinProviderCatalog(`${reason}:${delay}`)
        }, delay)
        providerCatalogRefreshTimers.add(timer)
      }
    }

    const syncSessionSnapshot = async (sessionID: string, force = false) => {
      if (!force && fullSyncedSessions.has(sessionID)) return

      const fallback = sdk.penguin ? store.session.find((item) => item.id === sessionID) : undefined
      const hydrated = await hydrateSessionSnapshot(sdk.client, sessionID, {
        fallbackSession: fallback,
      })
      setStore(
        produce((draft) => {
          if (sdk.penguin) {
            draft.session = upsertSessionRecord(draft.session, hydrated.session)
          }
          if (!sdk.penguin) {
            const match = Binary.search(draft.session, sessionID, (s) => s.id)
            if (match.found) draft.session[match.index] = hydrated.session
            if (!match.found) draft.session.splice(match.index, 0, hydrated.session)
          }
          const usage = parsePenguinUsage(hydrated.session)
          if (usage) draft.session_usage[sessionID] = usage
          draft.todo[sessionID] = hydrated.todo
          draft.message[sessionID] = sdk.penguin
            ? mergeHydratedMessages(draft.message[sessionID], hydrated.messages, draft.part)
            : hydrated.messages.map((x) => x.info)
          for (const message of hydrated.messages) {
            draft.part[message.info.id] = message.parts
          }
          draft.session_diff[sessionID] = hydrated.diff
        }),
      )
      fullSyncedSessions.add(sessionID)
      refreshSessionUsage(sessionID)
    }

    sdk.event.listen((e) => {
      const event = e.details
      if (sdk.penguin) {
        const activeSessionID = route.data.type === "session" ? route.data.sessionID : undefined
        if (
          shouldIgnorePenguinScopedEvent({
            activeSessionID,
            appDirectory: appDirectory(),
            event,
            sessionDirectory,
          })
        )
          return
        // The selected session uses the run state machine, including abort/error handling.
        if (extractSyncEventSessionID(event) !== activeSessionID) {
          const key = notificationEventKey(event)
          if (!key || !notifiedEventKeys.has(key)) {
            if (key) notifiedEventKeys.add(key)
            notifyForSyncEvent(event, store.notification_policy, {
              write: (text) => process.stdout.write(text),
              log: (payload) =>
                Log.Default.info("penguin notification", {
                  body: payload.body,
                  category: payload.category,
                  channel: payload.channel,
                  sessionID: payload.sessionID,
                  title: payload.title,
                }),
            })
          }
        }
      }
      const rawType = String((event as { type?: unknown }).type ?? "")
      const rawProps = (event as { properties?: unknown }).properties as Record<string, unknown> | undefined
      if (ELASTIC_EVENT_TYPES.has(rawType) && rawProps) {
        const sessionID = typeof rawProps.sessionID === "string" ? rawProps.sessionID : ""
        if (sessionID) {
          if (!store.elastic[sessionID]) {
            setStore("elastic", sessionID, emptyElasticSessionState())
          }
          setStore(
            "elastic",
            sessionID,
            produce((draft) => {
              applyElasticEvent(draft, rawType, rawProps)
            }),
          )
        }
        return
      }
      if (rawType === "tool.process.output" && rawProps) {
        const sessionID = typeof rawProps.sessionID === "string" ? rawProps.sessionID : ""
        const tail = typeof rawProps.output_tail === "string" ? rawProps.output_tail : ""
        if (sessionID && tail) {
          const messages = store.message[sessionID]
          if (messages && messages.length > 0) {
            for (let mi = messages.length - 1; mi >= 0; mi--) {
              const msg = messages[mi]
              if (!msg || msg.role !== "assistant") continue
              const parts = store.part[msg.id]
              if (!parts || parts.length === 0) continue
              const partIndex = parts.findLastIndex(
                (p) =>
                  p.type === "tool" &&
                  p.state.status === "running" &&
                  ["bash", "execute_command", "process_poll", "process_start"].includes(p.tool),
              )
              if (partIndex === -1) continue
              setStore(
                "part",
                msg.id,
                partIndex,
                produce((draft) => {
                  if (draft.type !== "tool" || draft.state.status !== "running") return
                  draft.state.metadata = {
                    ...(draft.state.metadata ?? {}),
                    output: tail,
                  }
                }),
              )
              break
            }
          }
        }
        return
      }
      switch (event.type) {
        case "session.error":
          if (event.properties.sessionID) sdk.programStatus.fail(event.properties.sessionID)
          break
        case "server.instance.disposed":
          fullSyncedSessions.clear()
          void bootstrap(true)
          break
        case "permission.replied": {
          const requests = store.permission[event.properties.sessionID]
          if (!requests) break
          const match = Binary.search(requests, event.properties.requestID, (r) => r.id)
          if (!match.found) break
          setStore(
            "permission",
            event.properties.sessionID,
            produce((draft) => {
              draft.splice(match.index, 1)
            }),
          )
          break
        }

        case "permission.asked": {
          const request = event.properties
          const requests = store.permission[request.sessionID]
          if (!requests) {
            setStore("permission", request.sessionID, [request])
            break
          }
          const match = Binary.search(requests, request.id, (r) => r.id)
          if (match.found) {
            setStore("permission", request.sessionID, match.index, reconcile(request))
            break
          }
          setStore(
            "permission",
            request.sessionID,
            produce((draft) => {
              draft.splice(match.index, 0, request)
            }),
          )
          break
        }

        case "question.replied":
        case "question.rejected": {
          const requests = store.question[event.properties.sessionID]
          if (!requests) break
          const match = Binary.search(requests, event.properties.requestID, (r) => r.id)
          if (!match.found) break
          setStore(
            "question",
            event.properties.sessionID,
            produce((draft) => {
              draft.splice(match.index, 1)
            }),
          )
          break
        }

        case "question.asked": {
          const request = event.properties
          const requests = store.question[request.sessionID]
          if (!requests) {
            setStore("question", request.sessionID, [request])
            break
          }
          const match = Binary.search(requests, request.id, (r) => r.id)
          if (match.found) {
            setStore("question", request.sessionID, match.index, reconcile(request))
            break
          }
          setStore(
            "question",
            request.sessionID,
            produce((draft) => {
              draft.splice(match.index, 0, request)
            }),
          )
          break
        }

        case "todo.updated":
          setStore("todo", event.properties.sessionID, event.properties.todos)
          break

        case "session.diff":
          setStore("session_diff", event.properties.sessionID, normalizeSessionDiff(event.properties.diff))
          break

        case "session.deleted": {
          const sessionID = event.properties.info.id
          const next = applySessionListEvent(store.session, event)
          if (next !== store.session) setStore("session", reconcile(next))
          fullSyncedSessions.delete(sessionID)
          setStore(
            produce((draft) => {
              const messages = draft.message[sessionID] ?? []
              for (const message of messages) {
                delete draft.part[message.id]
              }
              delete draft.message[sessionID]
              delete draft.todo[sessionID]
              delete draft.session_diff[sessionID]
              delete draft.session_status[sessionID]
              delete draft.session_usage[sessionID]
            }),
          )
          break
        }
        case "session.created":
        case "session.updated": {
          const next = applySessionListEvent(store.session, event)
          if (next !== store.session) setStore("session", reconcile(next))
          break
        }

        case "session.status": {
          setStore("session_status", event.properties.sessionID, event.properties.status)
          if (sdk.penguin && event.properties.status.type === "idle") {
            refreshSessionUsage(event.properties.sessionID)
          }
          break
        }

        case "message.updated": {
          const info = "info" in event.properties ? event.properties.info : event.properties
          if (!info || !("sessionID" in info)) break
          const normalized =
            info.role === "assistant"
              ? {
                  ...info,
                  parentID: info.parentID ?? "root",
                  agent: info.agent ?? "penguin",
                  path:
                    info.path ??
                    ({
                      cwd: process.cwd(),
                      root: process.cwd(),
                    } as const),
                  modelID: info.modelID ?? "penguin-default",
                  providerID: info.providerID ?? "penguin",
                  mode: info.mode ?? "chat",
                }
              : info
          const messages = store.message[normalized.sessionID]
          if (!messages) {
            setStore("message", normalized.sessionID, [normalized])
            break
          }
          if (sdk.penguin) {
            setStore("message", normalized.sessionID, upsertPenguinMessage(messages, normalized))
            const updated = store.message[normalized.sessionID]
            if (updated.length > 100) {
              const oldest = updated[0]
              batch(() => {
                setStore(
                  "message",
                  normalized.sessionID,
                  produce((draft) => {
                    draft.shift()
                  }),
                )
                setStore(
                  "part",
                  produce((draft) => {
                    delete draft[oldest.id]
                  }),
                )
              })
            }
            if (
              normalized.role === "assistant" &&
              typeof normalized.time === "object" &&
              !!normalized.time?.completed
            ) {
              refreshSessionUsage(normalized.sessionID)
            }
            break
          }
          const result = Binary.search(messages, normalized.id, (m) => m.id)
          if (result.found) {
            setStore("message", normalized.sessionID, result.index, reconcile(normalized))
            break
          }
          setStore(
            "message",
            normalized.sessionID,
            produce((draft) => {
              draft.splice(result.index, 0, normalized)
            }),
          )
          const updated = store.message[normalized.sessionID]
          if (updated.length > 100) {
            const oldest = updated[0]
            batch(() => {
              setStore(
                "message",
                normalized.sessionID,
                produce((draft) => {
                  draft.shift()
                }),
              )
              setStore(
                "part",
                produce((draft) => {
                  delete draft[oldest.id]
                }),
              )
            })
          }
          if (normalized.role === "assistant" && typeof normalized.time === "object" && !!normalized.time?.completed) {
            refreshSessionUsage(normalized.sessionID)
          }
          break
        }
        case "message.removed": {
          const messages = store.message[event.properties.sessionID]
          const result = Binary.search(messages, event.properties.messageID, (m) => m.id)
          if (result.found) {
            setStore(
              "message",
              event.properties.sessionID,
              produce((draft) => {
                draft.splice(result.index, 1)
              }),
            )
          }
          break
        }
        case "message.part.updated": {
          const parts = store.part[event.properties.part.messageID]
          if (!parts) {
            setStore("part", event.properties.part.messageID, [event.properties.part])
            break
          }
          const result = Binary.search(parts, event.properties.part.id, (p) => p.id)
          if (result.found) {
            setStore("part", event.properties.part.messageID, result.index, reconcile(event.properties.part))
            break
          }
          setStore(
            "part",
            event.properties.part.messageID,
            produce((draft) => {
              draft.splice(result.index, 0, event.properties.part)
            }),
          )
          break
        }

        case "message.part.removed": {
          const parts = store.part[event.properties.messageID]
          const result = Binary.search(parts, event.properties.partID, (p) => p.id)
          if (result.found)
            setStore(
              "part",
              event.properties.messageID,
              produce((draft) => {
                draft.splice(result.index, 1)
              }),
            )
          break
        }

        case "lsp.updated": {
          if (sdk.penguin) {
            const sid = extractSyncEventSessionID(event)
            const scopedDirectory = extractSyncEventDirectory(event) ?? resolveDirectory(sid)
            const normalizedScoped = normalizeSyncDirectory(scopedDirectory)
            const normalizedBase = appDirectory()
            if (!scopedDirectory) break
            if (normalizedScoped && normalizedBase && normalizedScoped !== normalizedBase) break
            const url = new URL("/lsp", sdk.url)
            url.searchParams.set("directory", scopedDirectory)
            sdk
              .fetch(url)
              .then((res) => (res.ok ? res.json() : []))
              .then((data) => setStore("lsp", reconcile(Array.isArray(data) ? data : [])))
              .catch(() => undefined)
            break
          }
          sdk.client.lsp.status().then((x) => setStore("lsp", x.data!))
          break
        }

        case "vcs.branch.updated": {
          setStore("vcs", { branch: event.properties.branch })
          break
        }
      }
      // Observe each transition even when the SDK batches several events.
      syncProgramStatus()
    })

    const exit = useExit()
    const args = useArgs()

    async function bootstrap(refreshActive = false) {
      profileStartup("sync.bootstrap.start", {
        penguin: sdk.penguin,
        refreshActive,
      })
      if (sdk.penguin) {
        fullSyncedSessions.clear()
        const directory = store.path.directory || sdk.directory || process.cwd()
        const timed = async <T,>(label: string, promise: Promise<T>) => {
          const start = Date.now()
          try {
            const result = await promise
            profileStartup(`sync.bootstrap.${label}.done`, {
              duration_ms: Date.now() - start,
            })
            return result
          } catch (error) {
            profileStartup(`sync.bootstrap.${label}.error`, {
              duration_ms: Date.now() - start,
              error: error instanceof Error ? error.message : String(error),
            })
            throw error
          }
        }
        const sessionsUrl = iife(() => {
          const url = new URL("/session", sdk.url)
          url.searchParams.set("directory", directory)
          url.searchParams.set("limit", "50")
          return url
        })
        const sessionsPromise = timed(
          "sessions",
          sdk
            .fetch(sessionsUrl)
            .then((res) => (res.ok ? res.json() : undefined))
            .then((data) => (Array.isArray(data) ? data : []))
            .catch(() => []),
        )
        const [providersData, providerListData, configData, providerAuthData, roster, commandsData, notificationData] =
          await Promise.all([
            timed(
              "config_providers",
              fetchBootstrapJson({
                fetch: sdk.fetch,
                path: new URL("/config/providers", sdk.url),
                endpoint: "/config/providers",
                fallback: undefined,
              }),
            ),
            timed(
              "provider",
              fetchBootstrapJson({
                fetch: sdk.fetch,
                path: new URL("/provider", sdk.url),
                endpoint: "/provider",
                fallback: undefined,
              }),
            ),
            timed(
              "config",
              fetchBootstrapJson({
                fetch: sdk.fetch,
                path: new URL("/config", sdk.url),
                endpoint: "/config",
                fallback: undefined,
              }),
            ),
            timed(
              "provider_auth",
              fetchBootstrapJson({
                fetch: sdk.fetch,
                path: new URL("/provider/auth", sdk.url),
                endpoint: "/provider/auth",
                fallback: undefined,
              }),
            ),
            timed(
              "agents",
              sdk
                .fetch(new URL("/api/v1/agents", sdk.url))
                .then((res) => (res.ok ? res.json() : undefined))
                .then((data) => (Array.isArray(data) ? data : []))
                .catch(() => []),
            ),
            timed(
              "commands",
              fetchBootstrapJson({
                fetch: sdk.fetch,
                path: new URL("/api/v1/commands", sdk.url),
                endpoint: "/api/v1/commands",
                fallback: undefined,
              }),
            ),
            timed(
              "notification_config",
              fetchBootstrapJson({
                fetch: sdk.fetch,
                path: new URL("/api/v1/notifications/config", sdk.url),
                endpoint: "/api/v1/notifications/config",
                fallback: undefined,
              }),
            ),
          ])
        const mapStart = Date.now()
        const bootstrapState = mapPenguinBootstrap({
          baseUrl: sdk.url,
          commandsData,
          configData,
          directory,
          notificationData,
          providerAuthData,
          providerListData,
          providersData,
          roster: Array.isArray(roster) ? roster : [],
          sessions: [],
        })
        profileStartup("sync.bootstrap.map.done", {
          duration_ms: Date.now() - mapStart,
        })
        batch(() => {
          setStore("provider", reconcile(bootstrapState.provider))
          setStore("provider_default", reconcile(bootstrapState.provider_default))
          setStore("provider_next", reconcile(bootstrapState.provider_next))
          setStore("provider_auth", reconcile(bootstrapState.provider_auth))
          setStore("agent", reconcile(bootstrapState.agent))
          setStore("command", reconcile(bootstrapState.command))
          setStore("config", reconcile(bootstrapState.config))
          setStore("notification_policy", reconcile(bootstrapState.notification_policy))
          setStore("path", reconcile(bootstrapState.path))
          setStore("status", "partial")
        })
        profileStartup("sync.bootstrap.primary_store.done")
        schedulePenguinProviderCatalogRefresh("sparse-primary")

        const sessionsStorePromise = sessionsPromise.then((sessionsData) => {
          const sessionsMapStart = Date.now()
          const sessionsState = mapPenguinBootstrap({
            baseUrl: sdk.url,
            commandsData,
            configData,
            directory,
            notificationData,
            providerAuthData,
            providerListData,
            providersData,
            roster: Array.isArray(roster) ? roster : [],
            sessions: Array.isArray(sessionsData) ? sessionsData : [],
          })
          profileStartup("sync.bootstrap.sessions_map.done", {
            duration_ms: Date.now() - sessionsMapStart,
          })
          batch(() => {
            setStore("session", reconcile(sessionsState.session))
            setStore("session_usage", reconcile(sessionsState.session_usage))
            setStore("session_status", reconcile(sessionsState.session_status))
          })
          profileStartup("sync.bootstrap.sessions_store.done", {
            sessions: sessionsState.session.length,
          })
        })

        const systemUrl = (pathname: string) => {
          const url = new URL(pathname, sdk.url)
          url.searchParams.set("directory", directory)
          return url
        }

        const systemStorePromise = Promise.all([
          timed(
            "lsp",
            fetchBootstrapJson({
              fetch: sdk.fetch,
              path: systemUrl("/lsp"),
              endpoint: "/lsp",
              fallback: [] as LspStatus[],
            }),
          ),
          timed(
            "formatter",
            fetchBootstrapJson({
              fetch: sdk.fetch,
              path: systemUrl("/formatter"),
              endpoint: "/formatter",
              fallback: [] as FormatterStatus[],
            }),
          ),
          timed(
            "vcs",
            fetchBootstrapJson({
              fetch: sdk.fetch,
              path: systemUrl("/vcs"),
              endpoint: "/vcs",
              fallback: undefined,
            }),
          ),
          timed(
            "path",
            fetchBootstrapJson({
              fetch: sdk.fetch,
              path: systemUrl("/path"),
              endpoint: "/path",
              fallback: undefined,
            }),
          ),
        ]).then((result) => {
          const lsp = result[0]
          const formatter = result[1]
          const vcs = result[2]
          const path = result[3]
          batch(() => {
            setStore("lsp", reconcile(Array.isArray(lsp) ? lsp : []))
            setStore("formatter", reconcile(Array.isArray(formatter) ? formatter : []))
            if (vcs) setStore("vcs", reconcile(vcs))
            if (path) setStore("path", reconcile(path))
          })
        })
        systemStorePromise.then(() => profileStartup("sync.bootstrap.system_store.done"))
        await Promise.all([sessionsStorePromise, systemStorePromise])
        setStore("status", "complete")
        const activeSessionID = route.data.type === "session" ? route.data.sessionID : undefined
        if (activeSessionID && (refreshActive || store.session.some((item) => item.id === activeSessionID))) {
          const hydrateStart = Date.now()
          await syncSessionSnapshot(activeSessionID, true)
          profileStartup("sync.bootstrap.active_session.done", {
            duration_ms: Date.now() - hydrateStart,
            sessionID: activeSessionID,
          })
        }
        profileStartup("sync.bootstrap.done")
        return
      }
      const start = Date.now() - 30 * 24 * 60 * 60 * 1000
      const sessionListPromise = sdk.client.session
        .list({ start: start })
        .then((x) => (x.data ?? []).toSorted((a, b) => a.id.localeCompare(b.id)))

      // blocking - include session.list when continuing a session
      const providersPromise = sdk.client.config.providers({}, { throwOnError: true })
      const providerListPromise = sdk.client.provider.list({}, { throwOnError: true })
      const agentsPromise = sdk.client.app.agents({}, { throwOnError: true })
      const configPromise = sdk.client.config.get({}, { throwOnError: true })
      const blockingRequests: Promise<unknown>[] = [
        providersPromise,
        providerListPromise,
        agentsPromise,
        configPromise,
        ...(args.continue ? [sessionListPromise] : []),
      ]

      await Promise.all(blockingRequests)
        .then(() => {
          const providersResponse = providersPromise.then((x) => x.data!)
          const providerListResponse = providerListPromise.then((x) => x.data!)
          const agentsResponse = agentsPromise.then((x) => x.data ?? [])
          const configResponse = configPromise.then((x) => x.data!)
          const sessionListResponse = args.continue ? sessionListPromise : undefined

          return Promise.all([
            providersResponse,
            providerListResponse,
            agentsResponse,
            configResponse,
            ...(sessionListResponse ? [sessionListResponse] : []),
          ]).then((responses) => {
            const providers = responses[0]
            const providerList = responses[1]
            const agents = responses[2]
            const config = responses[3]
            const sessions = responses[4]

            batch(() => {
              setStore("provider", reconcile(providers.providers))
              setStore("provider_default", reconcile(providers.default))
              setStore("provider_next", reconcile(providerList))
              setStore("agent", reconcile(agents))
              setStore("config", reconcile(config))
              if (sessions !== undefined) setStore("session", reconcile(sessions))
            })
          })
        })
        .then(() => {
          if (store.status !== "complete") setStore("status", "partial")
          // non-blocking
          Promise.all([
            ...(args.continue ? [] : [sessionListPromise.then((sessions) => setStore("session", reconcile(sessions)))]),
            sdk.client.command.list().then((x) => setStore("command", reconcile(x.data ?? []))),
            sdk.client.lsp.status().then((x) => setStore("lsp", reconcile(x.data!))),
            sdk.client.mcp.status().then((x) => setStore("mcp", reconcile(x.data!))),
            sdk.client.experimental.resource.list().then((x) => setStore("mcp_resource", reconcile(x.data ?? {}))),
            sdk.client.formatter.status().then((x) => setStore("formatter", reconcile(x.data!))),
            sdk.client.session.status().then((x) => {
              setStore("session_status", reconcile(x.data!))
            }),
            sdk.client.provider.auth().then((x) => setStore("provider_auth", reconcile(x.data ?? {}))),
            sdk.client.vcs.get().then((x) => setStore("vcs", reconcile(x.data))),
            sdk.client.path.get().then((x) => setStore("path", reconcile(x.data!))),
          ]).then(() => {
            setStore("status", "complete")
          })
        })
        .catch(async (e) => {
          Log.Default.error("tui bootstrap failed", {
            error: e instanceof Error ? e.message : String(e),
            name: e instanceof Error ? e.name : undefined,
            stack: e instanceof Error ? e.stack : undefined,
          })
          await exit(e)
        })
    }

    onMount(() => {
      void bootstrap()
    })
    onCleanup(() => {
      for (const timer of providerCatalogRefreshTimers) {
        clearTimeout(timer)
      }
      providerCatalogRefreshTimers.clear()
    })

    const result = {
      data: store,
      set: setStore,
      get status() {
        return store.status
      },
      get ready() {
        return store.status !== "loading"
      },
      session: {
        get(sessionID: string) {
          if (sdk.penguin) {
            return store.session.find((item) => item.id === sessionID)
          }
          const match = Binary.search(store.session, sessionID, (s) => s.id)
          if (match.found) return store.session[match.index]
          return undefined
        },
        status(sessionID: string) {
          const session = result.session.get(sessionID)
          if (!session) return "idle"
          if (session.time.compacting) return "compacting"
          const live = store.session_status[sessionID]
          if (live?.type === "busy") return "working"
          if (live?.type === "idle") return "idle"
          const messages = store.message[sessionID] ?? []
          const last = messages.at(-1)
          if (!last) return "idle"
          if (last.role !== "assistant") return "idle"
          return last.time.completed ? "idle" : "working"
        },
        async sync(sessionID: string) {
          await syncSessionSnapshot(sessionID)
        },
      },
      provider: {
        async refresh(reason = "manual") {
          await refreshPenguinProviderCatalog(reason)
        },
      },
      bootstrap,
    }
    return result
  },
})
