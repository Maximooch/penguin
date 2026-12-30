import { open } from "node:fs/promises"
import path from "node:path"

export class TranscriptExportError extends Error {}

const device = /^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]|conin\$|conout\$) *(?:\.|$)/i

/** The backend can describe a remote directory but cannot select a local write target. */
export async function exportTranscript(input: {
  directory: string
  filename: string
  transcript: string
  edit?: () => Promise<string | undefined>
}) {
  const root = process.cwd()
  if (!input.directory || !path.isAbsolute(input.directory) || path.relative(root, input.directory) !== "") {
    throw new TranscriptExportError("Open this session in its local project directory to export a file.")
  }
  const name = input.filename.trim()
  if (
    !name ||
    name.startsWith(".") ||
    /[<>:"/\\|?*\x00-\x1f\x7f]/.test(name) ||
    device.test(name) ||
    !/\.(md|markdown|txt)$/i.test(name)
  ) {
    throw new TranscriptExportError("Enter a plain .md or .txt filename without a directory.")
  }

  // Exclusive creation rejects existing files, hard links and dangling symlinks.
  // Keep the same descriptor across editing so a replaced name is never reopened.
  const file = await open(path.join(root, name), "wx", 0o600).catch((error: NodeJS.ErrnoException) => {
    if (error.code === "EEXIST") throw new TranscriptExportError("File already exists. Choose a new filename.")
    throw error
  })
  try {
    await file.writeFile(input.transcript, "utf8")
    const edited = await input.edit?.()
    if (edited !== undefined && edited !== input.transcript) {
      const data = Buffer.from(edited)
      const result = await file.write(data, 0, data.length, 0)
      if (result.bytesWritten !== data.length) throw new TranscriptExportError("Incomplete transcript write.")
      await file.truncate(data.length)
    }
    return name
  } finally {
    await file.close()
  }
}
