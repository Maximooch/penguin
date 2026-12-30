import { cmd } from "@/cli/cmd/cmd"
import { tui } from "./app"
import path from "path"
import { UI } from "@/cli/ui"
import { iife } from "@/util/iife"
import { Log } from "@/util/log"
import { withNetworkOptions } from "@/cli/network"
import type { Event } from "@opencode-ai/sdk/v2"
import { profileStartup } from "./util/startup-profile"

export const TuiThreadCommand = cmd({
  command: "$0 [project]",
  describe: "start Penguin TUI",
  builder: (yargs) =>
    withNetworkOptions(yargs)
      .positional("project", {
        type: "string",
        describe: "path to start Penguin in",
      })
      .option("model", {
        type: "string",
        alias: ["m"],
        describe: "model to use in the format of provider/model",
      })
      .option("continue", {
        alias: ["c"],
        describe: "continue the last session",
        type: "boolean",
      })
      .option("session", {
        alias: ["s"],
        type: "string",
        describe: "session id to continue",
      })
      .option("prompt", {
        type: "string",
        describe: "prompt to use",
      })
      .option("agent", {
        type: "string",
        describe: "agent to use",
      })
      .option("url", {
        type: "string",
        describe: "penguin web server url",
      }),
  handler: async (args) => {
    profileStartup("thread.handler.start", {
      has_project: Boolean(args.project),
      has_prompt: Boolean(args.prompt),
      has_session: Boolean(args.session),
    })
    // Resolve relative paths against PWD to preserve behavior when using --cwd flag
    const cwdStart = Date.now()
    const baseCwd = process.env.PWD ?? process.cwd()
    const cwd = args.project ? path.resolve(baseCwd, args.project) : baseCwd
    profileStartup("thread.cwd.done", {
      duration_ms: Date.now() - cwdStart,
      cwd,
    })
    try {
      const chdirStart = Date.now()
      process.chdir(cwd)
      profileStartup("thread.chdir.done", {
        duration_ms: Date.now() - chdirStart,
      })
    } catch (e) {
      UI.error("Failed to change directory to " + cwd)
      return
    }

    process.on("uncaughtException", (e) => {
      Log.Default.error(e)
    })
    process.on("unhandledRejection", (e) => {
      Log.Default.error(e)
    })

    const promptStart = Date.now()
    const prompt = await iife(async () => {
      const piped = !process.stdin.isTTY ? await Bun.stdin.text() : undefined
      if (!args.prompt) return piped
      return piped ? piped + "\n" + args.prompt : args.prompt
    })
    profileStartup("thread.prompt.done", {
      duration_ms: Date.now() - promptStart,
      stdin_tty: process.stdin.isTTY,
      has_prompt: Boolean(prompt),
    })

    const url = args.url ?? process.env.PENGUIN_WEB_URL ?? "http://127.0.0.1:9000"
    const sessionID = args.session

    profileStartup("thread.tui.call", {
      url,
      has_session: Boolean(sessionID),
    })
    // Penguin connects directly to its backend. Only the launcher manages updates.
    await tui({
      url,
      directory: cwd,
      penguin: true,
      sessionID,
      args: {
        continue: args.continue,
        sessionID: args.session,
        agent: args.agent,
        model: args.model,
        prompt,
      },
    })
  },
})
