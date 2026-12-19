/**
 * Общее для плагинов OpenCode (index.ts — сервер, tui.ts — TUI): адрес сервера, запросы к нему по К2 и журнал
 * plugin.log. Запросы обоих плагинов одного процесса уходят по одному, в порядке вызовов.
 */
import { mkdirSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"

const DEFAULT_SERVER_URL = "http://127.0.0.1:8737"
const HARNESS = "opencode"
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

/** Адрес сервера: TTS_SERVER_URL, иначе ${DEFAULT_SERVER_URL}; читается на каждый запрос. */
export function serverUrl(): string {
  const fromEnv = process.env.TTS_SERVER_URL?.trim()
  return (fromEnv || DEFAULT_SERVER_URL).replace(/\/+$/, "")
}

let requests: Promise<void> = Promise.resolve()

/** Запрос к серверу по очереди за предыдущими; сбой — строка в журнал, исключение наружу не уходит. */
function request(method: string, path: string, body: Record<string, unknown> | null, label: string): Promise<void> {
  requests = requests.then(async () => {
    const url = serverUrl()
    try {
      const response = await fetch(`${url}${path}`, {
        method,
        headers: body === null ? undefined : { "Content-Type": "application/json" },
        body: body === null ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      })
      if (!response.ok) {
        log(`${label}: ${method} ${url}${path} ответил ${response.status}: ${await response.text()}`)
        return
      }
      log(label)
    } catch (error) {
      log(`${label}: сервер ${url} недоступен: ${String(error)}`)
    }
  })
  return requests
}

/** Строка журнала запроса: что и, если задано, откуда. */
function what(request: string, note: string): string {
  return note ? `${request} (${note})` : request
}

function sessionPath(sessionID: string): string {
  return `/sessions/${encodeURIComponent(sessionID)}`
}

/** Сессия открыта: POST /sessions; повторное открытие сервер принимает (200). */
export function addSession(sessionID: string, directory: string, note = ""): Promise<void> {
  const body = { session_id: sessionID, cwd: directory, harness: HARNESS }
  return request("POST", "/sessions", body, what(`session add ${sessionID} ${directory}`, note))
}

/** Сессия выбрана: POST /sessions/{id}/select. */
export function selectSession(sessionID: string, note = ""): Promise<void> {
  return request("POST", `${sessionPath(sessionID)}/select`, null, what(`session select ${sessionID}`, note))
}

/** Сессия закрыта: DELETE /sessions/{id}. */
export function removeSession(sessionID: string, note = ""): Promise<void> {
  return request("DELETE", sessionPath(sessionID), null, what(`session remove ${sessionID}`, note))
}

/** Речь ответа: POST /sessions/{id}/messages с kind "reply". */
export function speakReply(sessionID: string, text: string): Promise<void> {
  const body = { text, kind: "reply" }
  return request("POST", `${sessionPath(sessionID)}/messages`, body, `reply ${sessionID} ${text.length} chars: ${text.slice(0, 80)}`)
}
