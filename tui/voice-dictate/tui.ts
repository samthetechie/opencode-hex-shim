import { execFile } from "node:child_process"
import { existsSync, mkdirSync, readFileSync, appendFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { Plugin } from "@opencode/plugin/tui"

const HOME = homedir()
const UID = typeof process.getuid === "function" ? process.getuid() : 1000
const IS_TERMUX = Boolean(
  (process.env.PREFIX || "").includes("com.termux") ||
    process.env.TERMUX_VERSION ||
    existsSync("/data/data/com.termux/files/usr"),
)
const RUNTIME_DIR =
  process.env.DICTATE_RUNTIME_DIR ||
  process.env.XDG_RUNTIME_DIR ||
  (IS_TERMUX
    ? process.env.TMPDIR || join(process.env.PREFIX || "/data/data/com.termux/files/usr", "tmp")
    : `/run/user/${UID}`)
const DICTATE = process.env.DICTATE_BIN || join(HOME, "bin/dictate.py")
const CONFIG = process.env.OPENCODE_HEX_SHIM_CONFIG || join(HOME, ".config/opencode-hex-shim/config.json")
const STATE_DIR = join(process.env.XDG_STATE_HOME || join(HOME, ".local/state"), "opencode-voice-tui")
const LOG = join(STATE_DIR, "plugin.log")

function log(message: string) {
  try {
    mkdirSync(STATE_DIR, { recursive: true })
    appendFileSync(LOG, `${new Date().toISOString()} ${message}\n`)
  } catch {
    // logging must never break dictation
  }
}

function dictateEnv(): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env, XDG_RUNTIME_DIR: RUNTIME_DIR }
  try {
    const cfg = JSON.parse(readFileSync(CONFIG, "utf8"))
    if (Array.isArray(cfg.stt_urls) && cfg.stt_urls.length > 0) env.STT_URL = String(cfg.stt_urls[0])
    if (cfg.stt_model) env.STT_MODEL = String(cfg.stt_model)
    if (cfg.language) env.STT_LANG = String(cfg.language)
  } catch {
    // no shared config: dictate.py uses its local Vosk fallback
  }
  return env
}

function runDictate(args: string[], timeout: number): Promise<{ code: number | string; stdout: string; stderr: string }> {
  return new Promise((resolve) => {
    execFile(
      DICTATE,
      args,
      { env: dictateEnv(), timeout, maxBuffer: 1024 * 1024 },
      (error: any, stdout: string, stderr: string) => {
        const code = error ? (error.code ?? 1) : 0
        resolve({ code, stdout: String(stdout ?? ""), stderr: String(stderr ?? "") })
      },
    )
  })
}

function recordingActive(): boolean {
  try {
    const state = JSON.parse(readFileSync(join(RUNTIME_DIR, `dictate-${UID}`, "state.json"), "utf8"))
    if (state.engine === "termux") return true
    const pid = Number(state.pid)
    if (!Number.isInteger(pid) || pid <= 0) return false
    try {
      process.kill(pid, 0)
      return true
    } catch {
      return false
    }
  } catch {
    return false
  }
}

function insertIntoPrompt(context: any, text: string): "editor" | "appendPrompt" | null {
  const editor = context.renderer?.currentFocusedEditor
  if (editor && typeof editor.insertText === "function") {
    editor.insertText(text)
    return "editor"
  }
  const tui = context.client?.tui
  if (tui && typeof tui.appendPrompt === "function") {
    Promise.resolve(tui.appendPrompt({ body: { text } })).catch((error: unknown) => {
      log(`appendPrompt failed: ${String(error)}`)
    })
    return "appendPrompt"
  }
  return null
}

export default Plugin.define({
  id: "voice.dictate",
  setup(context) {
    log("plugin loaded")
    let busy = false

    async function toggle() {
      if (busy) {
        context.ui.toast.show({ message: "Still working; please wait…", variant: "info", duration: 2500 })
        return
      }
      if (!existsSync(DICTATE)) {
        context.ui.toast.show({ message: `Dictation script not found: ${DICTATE}`, variant: "error", duration: 5000 })
        return
      }

      busy = true
      try {
        if (!recordingActive()) {
          const started = await runDictate(["start"], 15000)
          if (started.code !== 0 || !recordingActive()) {
            log(`start failed code=${started.code} stderr=${started.stderr.trim().slice(0, 300)}`)
            context.ui.toast.show({
              message: `Could not start recording: ${started.stderr.trim().split("\n").pop() || started.code}`,
              variant: "error",
              duration: 5000,
            })
            return
          }
          log("recording started")
          context.ui.toast.show({ message: "Listening… press Alt+D again to stop", variant: "info", duration: 5000 })
          return
        }

        context.ui.toast.show({ message: "Transcribing…", variant: "info", duration: 15000 })
        const stopped = await runDictate(["stop"], 45000)
        const text = stopped.stdout.trim()
        log(`stopped code=${stopped.code} chars=${text.length} stderr=${stopped.stderr.trim().slice(0, 200)}`)
        if (!text) {
          context.ui.toast.show({
            message: stopped.code === 0 ? "Heard nothing" : `Dictation failed: ${stopped.stderr.trim().slice(0, 120) || stopped.code}`,
            variant: stopped.code === 0 ? "warning" : "error",
            duration: 5000,
          })
          return
        }
        const via = insertIntoPrompt(context, text)
        if (via) {
          log(`inserted chars=${text.length} via=${via}`)
          context.ui.toast.show({
            message: `Dictated (${text.length} chars)`,
            variant: "success",
            duration: 1500,
          })
          return
        }
        log("no focused editor for transcript")
        context.ui.toast.show({
          message: `No focused prompt to insert into: ${text}`,
          variant: "warning",
          duration: 10000,
        })
      } finally {
        busy = false
      }
    }

    context.keymap.layer(() => ({
      mode: "global",
      priority: 10,
      commands: [
        {
          id: "voice.dictate",
          title: "Dictate",
          description: "Record from the microphone and transcribe via the configured Whisper endpoint",
          group: "Voice",
          bind: "alt+d",
          palette: true,
          slash: { name: "dictate", aliases: ["voice"] },
          run: toggle,
        },
      ],
    }))
  },
})
