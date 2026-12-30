import { afterEach, beforeEach, expect, test } from "bun:test"
import { link, mkdtemp, readFile, rename, rm, stat, symlink, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import path from "node:path"
import { exportTranscript, TranscriptExportError } from "../../src/cli/cmd/tui/util/transcript-export"

const cwd = process.cwd()
let directory: string

beforeEach(async () => {
  directory = await mkdtemp(path.join(tmpdir(), "penguin-export-"))
  process.chdir(directory)
  directory = process.cwd()
})

afterEach(async () => {
  process.chdir(cwd)
  await rm(directory, { recursive: true, force: true })
})

const save = (filename: string, edit?: () => Promise<string | undefined>) =>
  exportTranscript({ directory, filename, transcript: "private transcript", edit })

test("exports exclusively and keeps edited UTF-8 byte length", async () => {
  expect(await save(" notes.md ", async () => "🐧")).toBe("notes.md")
  expect(await readFile("notes.md", "utf8")).toBe("🐧")
  if (process.platform !== "win32") expect((await stat("notes.md")).mode & 0o077).toBe(0)
  await expect(save("notes.md")).rejects.toThrow("already exists")
  expect(await readFile("notes.md", "utf8")).toBe("🐧")
})

test("rejects separators, drive and device names, hidden files and alternate streams", async () => {
  for (const name of [
    "", "..", "../private.md", "..\\private.txt", "dir/file.md", "C:\\file.md", "C:file.md",
    "/tmp/file.md", "\\\\host\\share\\file.md", "data:stream.md", "COM1.md", "NUL .txt",
    ".env", ".hidden.md", "file.cmd", "odd\nname.md", "a\0.md",
  ]) {
    await expect(save(name)).rejects.toBeInstanceOf(TranscriptExportError)
  }
  await expect(exportTranscript({ directory: cwd, filename: "notes.md", transcript: "secret" })).rejects.toThrow(
    "local project directory",
  )
})

test("never follows an existing link or reopens a name replaced while editing", async () => {
  await writeFile("target.txt", "untouched")
  await link("target.txt", "hard.md")
  await expect(save("hard.md")).rejects.toThrow("already exists")
  if (process.platform !== "win32") {
    await symlink("missing.txt", "soft.md")
    await expect(save("soft.md")).rejects.toThrow("already exists")
  }
  await save("notes.txt", async () => {
    await rename("notes.txt", "original.txt")
    await link("target.txt", "notes.txt")
    return "edited"
  })
  expect(await readFile("original.txt", "utf8")).toBe("edited")
  expect(await readFile("target.txt", "utf8")).toBe("untouched")
})
