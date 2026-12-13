/**
 * Общее для плагинов OpenCode (index.ts — сервер, tui.ts — TUI): адрес плеера, запросы к нему по сети и журнал
 * plugin.log. Запросы обоих плагинов одного процесса уходят по одному, в порядке вызовов.
 */
import { mkdirSync, readFileSync, writeFileSync } from "node:fs"
import { homedir, tmpdir } from "node:os"
import { join } from "node:path"

const APP_DIR = "tts-player"
const PLAYER_SETTINGS_FILE = "settings.json"
const DEFAULT_LISTEN_HOST = "127.0.0.1"
const DEFAULT_LISTEN_PORT = 8737
const REQUEST_TIMEOUT_MS = 5000
const STATE_DIR = "tts-player-opencode"

/** Состояние плагина (журнал, маркеры, вкладки): $XDG_RUNTIME_DIR, на macOS $TMPDIR, иначе временный каталог. */
function runtimeBase(): string {
  if (process.env.XDG_RUNTIME_DIR) return process.env.XDG_RUNTIME_DIR
  return tmpdir()
}

export function stateDir(): string | null {
  return join(runtimeBase(), STATE_DIR)
}

export function log(line: string): void {
  const dir = stateDir()
  if (dir === null) return
  try {
    mkdirSync(dir, { recursive: true })
    writeFileSync(join(dir, "plugin.log"), `${new Date().toISOString()} ${line}\n`, { flag: "a" })
  } catch {
    // журнал не важнее озвучки
  }
}

/** Слушающий адрес по всем интерфейсам — к нему со своей машины ходим через 127.0.0.1. */
function connectHost(host: string): string {
  if (host === "0.0.0.0" || host === "::" || host === "") return DEFAULT_LISTEN_HOST
  return host.includes(":") ? `[${host}]` : host
}

/**
 * Адрес плеера: TTS_PLAYER_URL, иначе listen_host/listen_port из settings.json плеера на этой машине
 * ($XDG_CONFIG_HOME/tts-player, без него ~/.config/tts-player), иначе значения плеера по умолчанию. Порт 0 — плеер по
 * сети не слушает: null.
 */
export function playerUrl(): string | null {
  const fromEnv = process.env.TTS_PLAYER_URL?.trim()
  if (fromEnv) return fromEnv.replace(/\/+$/, "")
  let host = DEFAULT_LISTEN_HOST
  let port = DEFAULT_LISTEN_PORT
  const configHome = process.env.XDG_CONFIG_HOME || join(homedir(), ".config")
  try {
    const settings = JSON.parse(readFileSync(join(configHome, APP_DIR, PLAYER_SETTINGS_FILE), "utf8"))
    if (typeof settings?.listen_host === "string" && settings.listen_host) host = settings.listen_host
    if (Number.isInteger(settings?.listen_port) && settings.listen_port >= 0 && settings.listen_port <= 65535) {
      port = settings.listen_port
    }
  } catch {
    // файла нет или он битый — как у плеера: значения по умолчанию
  }
  if (port === 0) return null
  return `http://${connectHost(host)}:${port}`
}

let requests: Promise<void> = Promise.resolve()

/** Запрос к плееру по очереди за предыдущими; сбой — строка в журнал, исключение наружу не уходит. */
export function post(path: string, body: Record<string, unknown>, what: string): Promise<void> {
  requests = requests.then(async () => {
    const url = playerUrl()
    if (url === null) {
      log(`${what}: плеер не слушает сеть (listen_port 0), пропущено`)
      return
    }
    try {
      const response = await fetch(`${url}${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      })
      if (!response.ok) {
        log(`${what}: ${url}${path} ответил ${response.status}: ${await response.text()}`)
        return
      }
      log(what)
    } catch (error) {
      log(`${what}: плеер ${url} недоступен: ${String(error)}`)
    }
  })
  return requests
}

/** Строка журнала запроса: что и, если задано, откуда. */
function what(request: string, note: string): string {
  return note ? `${request} (${note})` : request
}

/** Запрос `tts-player session add` (контракт (14)) через POST /session; add идемпотентен (повторный — no-op). */
export function addSession(sessionID: string, directory: string, note = ""): Promise<void> {
  return post("/session", { op: "add", session: sessionID, cwd: directory }, what(`session add ${sessionID} ${directory}`, note))
}

/** Запрос `tts-player session select` через POST /session: открыть сессию; при отжатой ⏩ плеер его не выполняет. */
export function selectSession(sessionID: string, note = ""): Promise<void> {
  return post("/session", { op: "select", session: sessionID }, what(`session select ${sessionID}`, note))
}

/** Запрос `tts-player session remove` через POST /session: сессия кончилась, плеер убирает её и её сообщения. */
export function removeSession(sessionID: string, note = ""): Promise<void> {
  return post("/session", { op: "remove", session: sessionID }, what(`session remove ${sessionID}`, note))
}
