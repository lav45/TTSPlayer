/**
 * Плагин OpenCode: ответы OpenCode озвучиваются в TTS Player так же, как ответы Claude Code.
 *
 * Claude Code зовёт `tts-player-hook stop|post-tool-use` на события хуков. У OpenCode таких хуков нет, зато есть поток
 * событий сервера: на каждое завершение шага (`session.step.ended`) здесь берётся текст ответа ассистента из
 * `ctx.session.context` и кладётся задачей в очередь хука плеера ($XDG_RUNTIME_DIR/tts-player/hook-queue) — тот же вход,
 * куда пишет `claude-tts speak` хука Claude Code. Дальше всё делает плеер: хранит текст, отдаёт демону, синтезирует,
 * делит на предложения.
 *
 * Сессии: `session.created` добавляет сессию в список плеера (`session add`); дочерние сессии субагентов в список не
 * попадают — их текст уходит в корневую сессию, как хук субагента в Claude Code. `session.deleted` убирает сессию из
 * списка. Переключение активной сессии остаётся за пользователем: плеер сам решает, чья речь звучит, а чья копится
 * отложенной (⏩ влияет на это по своим правилам, как и в Claude Code).
 *
 * Задача пишется атомарно: временный *.tmp рядом и rename. Повторный забор того же текста (плагин загружен дважды, шаг
 * пришёл в два экземпляра) отсекает маркер `seen/` — файл открывается с O_EXCL, побеждает один.
 */
import { createHash, randomBytes } from "node:crypto"
import {
  closeSync,
  mkdirSync,
  openSync,
  readFileSync,
  readdirSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs"
import { homedir } from "node:os"
import { basename, join } from "node:path"

import { Plugin } from "@opencode/plugin"

const APP_DIR = "tts-player"
const STATE_DIR = "tts-player-opencode"
const DEFAULT_MAX_CHARS = 10000
const MARKER_TTL_SECONDS = 3 * 24 * 60 * 60
const CONTEXT_ATTEMPTS = 10
const CONTEXT_DELAY_MS = 100

interface SessionInfo {
  id?: string
  sessionID?: string
  parentID?: string
  title?: string
  location?: { directory?: string }
  directory?: string
}

interface ContentEntry {
  type?: string
  text?: string
}

interface MessageInfo {
  id?: string
  type?: string
  summary?: boolean
  content?: ContentEntry[]
}

interface PluginEvent {
  type: string
  created?: number
  data?: Record<string, unknown>
  location?: { directory?: string }
}

/**
 * Часть API плагина OpenCode (v2), которой пользуется этот плагин. Типы пакета @opencode/plugin в установленной версии
 * отстают от сервера, поэтому контекст описывается тем минимумом, что проверен на живом потоке событий.
 */
interface PluginContext {
  session: {
    get(input: { sessionID: string }): Promise<SessionInfo>
    context(input: { sessionID: string }): Promise<MessageInfo[]>
  }
  event: {
    subscribe(options?: { signal?: AbortSignal }): AsyncIterable<PluginEvent>
  }
}

interface Voice {
  speak: boolean
  reason: string
  persona: string
  speed?: number
  speedMethod: string
  maxChars: number
}

/** Пути плеера и состояние плагина; без каталога сеанса ($XDG_RUNTIME_DIR / $TMPDIR) — null. */
function runtimeBase(): string | null {
  if (process.env.XDG_RUNTIME_DIR) return process.env.XDG_RUNTIME_DIR
  if (process.platform === "darwin" && process.env.TMPDIR) return process.env.TMPDIR
  return null
}

function stateDir(): string | null {
  const base = runtimeBase()
  return base ? join(base, STATE_DIR) : null
}

function log(line: string): void {
  const dir = stateDir()
  if (dir === null) return
  try {
    mkdirSync(dir, { recursive: true })
    writeFileSync(join(dir, "plugin.log"), `${new Date().toISOString()} ${line}\n`, { flag: "a" })
  } catch {
    // журнал не важнее озвучки
  }
}

function controlDir(): string | null {
  const base = runtimeBase()
  return base ? join(base, APP_DIR, "control") : null
}

function hookQueueDir(): string | null {
  const base = runtimeBase()
  return base ? join(base, APP_DIR, "hook-queue") : null
}

/** Запись файла атомарно: *.tmp рядом, затем rename; полузаписанного плеер не увидит. */
function writeAtomic(dir: string, name: string, data: string): void {
  mkdirSync(dir, { recursive: true })
  const tmp = join(dir, `.${name}.${randomBytes(4).toString("hex")}.tmp`)
  writeFileSync(tmp, data)
  renameSync(tmp, join(dir, name))
}

/**
 * Запрос `tts-player session add` в control/ — тот же контракт (14), что у CLI плеера. Плеер забирает запросы по
 * порядку имён; add идемпотентен (повторный — no-op).
 */
function addSession(sessionID: string, directory: string): void {
  const dir = controlDir()
  if (dir === null) {
    log(`session add ${sessionID}: нет каталога сеанса ($XDG_RUNTIME_DIR/$TMPDIR)`)
    return
  }
  const request = { op: "add", session: sessionID, cwd: directory }
  writeAtomic(dir, `${Date.now()}-${randomBytes(3).toString("hex")}.json`, JSON.stringify(request))
  log(`session add ${sessionID} ${directory}`)
}

function removeSession(sessionID: string): void {
  const dir = controlDir()
  if (dir === null) return
  const request = { op: "remove", session: sessionID }
  writeAtomic(dir, `${Date.now()}-${randomBytes(3).toString("hex")}.json`, JSON.stringify(request))
  log(`session remove ${sessionID}`)
}

/** Голос из ~/.claude-tts/config.json (общая персона); режим не queue или muted — речи нет, как у хука. */
function readVoice(): Voice {
  const silent = (reason: string): Voice => ({ speak: false, reason, persona: "", speedMethod: "", maxChars: DEFAULT_MAX_CHARS })
  let config: Record<string, any>
  try {
    config = JSON.parse(readFileSync(join(homedir(), ".claude-tts", "config.json"), "utf8"))
  } catch (error) {
    return silent(`config.json не читается: ${String(error)}`)
  }
  if (config?.mode !== "queue") return silent(`режим claude-tts ${config?.mode ?? "direct"}, плеер не участвует`)
  if (config?.muted === true) return silent("озвучка выключена (muted)")
  const persona = typeof config.active_persona === "string" ? config.active_persona : ""
  const settings = persona && config.personas ? config.personas[persona] : undefined
  const speed = typeof settings?.speed === "number" ? settings.speed : undefined
  const speedMethod = typeof settings?.speed_method === "string" ? settings.speed_method : ""
  const maxChars = typeof settings?.max_chars === "number" && settings.max_chars > 0
    ? settings.max_chars
    : DEFAULT_MAX_CHARS
  return { speak: true, reason: "", persona, speed, speedMethod, maxChars }
}

/** Маркер «этот текст уже отправлен»: O_EXCL, побеждает один из двух экземпляров плагина. */
function claim(key: string): boolean {
  const dir = stateDir()
  if (dir === null) return false
  const seen = join(dir, "seen")
  try {
    mkdirSync(seen, { recursive: true })
    closeSync(openSync(join(seen, key), "wx"))
    return true
  } catch {
    return false
  }
}

function cleanMarkers(): void {
  const dir = stateDir()
  if (dir === null) return
  const seen = join(dir, "seen")
  const threshold = Date.now() / 1000 - MARKER_TTL_SECONDS
  try {
    for (const name of readdirSync(seen)) {
      const path = join(seen, name)
      try {
        if (statSync(path).mtimeMs / 1000 < threshold) unlinkSync(path)
      } catch {
        // маркер удалили параллельно — не важно
      }
    }
  } catch {
    // каталога ещё нет
  }
}

/** Плеер запущен: PID из player.lock жив. Не запущен — задачи в очередь не кладём, речь пропускается. */
function playerAlive(): boolean {
  const base = runtimeBase()
  if (base === null) return false
  try {
    const pid = Number.parseInt(readFileSync(join(base, APP_DIR, "player.lock"), "utf8").trim(), 10)
    if (!Number.isInteger(pid) || pid <= 0) return false
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

/** Задача в очередь хука плеера: те же поля, что пишет `claude-tts speak` (persona/speed нужны демону). */
function enqueue(sessionID: string, directory: string, text: string, voice: Voice, marker: string): void {
  const dir = hookQueueDir()
  if (dir === null) {
    log("очередь хука недоступна: нет каталога сеанса")
    return
  }
  if (!playerAlive()) {
    log(`enqueue ${sessionID}: плеер не запущен, речь пропущена`)
    return
  }
  if (!claim(marker)) return
  const task: Record<string, unknown> = {
    id: randomBytes(8).toString("hex"),
    timestamp: Date.now() / 1000,
    session_id: sessionID,
    project: basename(directory || ""),
    text,
  }
  if (voice.persona) task.persona = voice.persona
  if (voice.speed !== undefined) task.speed = voice.speed
  if (voice.speedMethod) task.speed_method = voice.speedMethod
  const tag = createHash("sha1").update(marker).digest("hex").slice(0, 16)
  const name = `${(Date.now() / 1000).toFixed(6)}_${tag}.json`
  writeAtomic(dir, name, JSON.stringify(task))
  log(`enqueue ${sessionID} ${text.length} chars: ${text.slice(0, 80)}`)
}

/** Идентификатор сессии из объекта v2: у session.created он в поле sessionID, у session.get — в id. */
function sessionIDOf(value: unknown): string {
  if (typeof value !== "object" || value === null) return ""
  const info = value as SessionInfo
  if (typeof info.sessionID === "string") return info.sessionID
  if (typeof info.id === "string") return info.id
  return ""
}

function directoryOf(value: unknown, event: PluginEvent): string {
  if (typeof value === "object" && value !== null) {
    const info = value as SessionInfo
    if (typeof info.location?.directory === "string") return info.location.directory
    if (typeof info.directory === "string") return info.directory
  }
  return event.location?.directory ?? ""
}

/**
 * Корневая сессия: сессия субагента (parentID) отдаёт текст корневой — плеер показывает папки, а не деревья; так же
 * хук субагента в Claude Code говорит в сессию, его запустившую.
 */
class Sessions {
  private readonly roots = new Map<string, string>()
  private readonly directories = new Map<string, string>()
  private readonly registered = new Set<string>()

  seed(sessionID: string, parentID: string, directory: string): void {
    this.roots.set(sessionID, parentID)
    if (directory) this.directories.set(parentID, directory)
  }

  root(sessionID: string): string {
    let current = sessionID
    for (let depth = 0; depth < 16; depth++) {
      const next = this.roots.get(current)
      if (next === undefined || next === current) return current
      current = next
    }
    return current
  }

  directory(sessionID: string): string {
    return this.directories.get(sessionID) ?? ""
  }

  async resolve(ctx: PluginContext, sessionID: string, directory: string): Promise<string> {
    if (this.roots.has(sessionID)) return this.root(sessionID)
    let current = sessionID
    let currentDirectory = directory
    for (let depth = 0; depth < 16; depth++) {
      const info = await this.get(ctx, current)
      const parent = typeof info?.parentID === "string" ? info.parentID : ""
      const infoDirectory = directoryOf(info, { type: "" })
      if (infoDirectory) currentDirectory = infoDirectory
      this.roots.set(current, parent || current)
      if (!parent) break
      current = parent
    }
    this.roots.set(sessionID, current)
    if (currentDirectory) this.directories.set(current, currentDirectory)
    return current
  }

  register(sessionID: string, directory: string): void {
    if (this.registered.has(sessionID)) return
    if (!directory) {
      log(`session ${sessionID}: каталог неизвестен, добавление отложено`)
      return
    }
    this.registered.add(sessionID)
    this.directories.set(sessionID, directory)
    addSession(sessionID, directory)
  }

  private async get(ctx: PluginContext, sessionID: string): Promise<SessionInfo | undefined> {
    try {
      const info = await ctx.session.get({ sessionID })
      if (typeof info?.location?.directory === "string") this.directories.set(sessionID, info.location.directory)
      return info
    } catch (error) {
      log(`session get ${sessionID}: ${String(error)}`)
      return undefined
    }
  }
}

/** Текст ответа ассистента: только верхние части content с type=text (рассуждения и вывод инструментов — не речь). */
function messageText(message: MessageInfo): string {
  const parts = Array.isArray(message.content) ? message.content : []
  return parts
    .filter((part) => part?.type === "text" && typeof part.text === "string")
    .map((part) => part.text as string)
    .join("\n\n")
}

async function findMessage(ctx: PluginContext, sessionID: string, messageID: string): Promise<MessageInfo | undefined> {
  for (let attempt = 0; attempt < CONTEXT_ATTEMPTS; attempt++) {
    try {
      const messages = await ctx.session.context({ sessionID })
      const message = messages.find((item) => item?.id === messageID)
      if (message && message.type === "assistant") return message
    } catch (error) {
      log(`session context ${sessionID}: ${String(error)}`)
    }
    await new Promise((resolve) => setTimeout(resolve, CONTEXT_DELAY_MS))
  }
  return undefined
}

/** Вырезать блоки ``` и ~~~ (незакрытый — до конца ответа), как фильтр claude-tts. */
function removeFences(text: string): string {
  const out: string[] = []
  let fence: { char: string; length: number } | null = null
  for (const line of text.split("\n")) {
    const match = line.match(/^[ \t]*(`{3,}|~{3,})/)
    if (fence === null) {
      if (match && !(match[1][0] === "`" && line.slice(match[0].length).includes("`"))) {
        fence = { char: match[1][0], length: match[1].length }
        continue
      }
      out.push(line)
    } else if (match && match[1][0] === fence.char && match[1].length >= fence.length
      && line.slice(match[0].length).trim() === "") {
      fence = null
    }
  }
  return out.join("\n")
}

/** Markdown, URL, таблицы и прочее, что плохо звучит; правила повторяют filter_text из claude-tts. */
function filterSpeech(raw: string): string {
  let text = raw.replace(/\r\n?/g, "\n")
  text = removeFences(text)
  text = text.split("\n").filter((line) => !/^[ \t]*\|/.test(line)).join("\n")
  text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
  text = text.replace(/\[([^\]]*)\]\([^)]*\)/g, " $1 ")
  text = text.replace(/^[ \t]*[-*][ \t]+https?:\S+.*$/gm, "")
  text = text.replace(/(?:https?:\/\/|www\.)\S+/gi, " ")
  text = text.replace(/\S*https?%3A%2F%2F\S*/gi, " ")
  text = text.replace(/<thinking>[\s\S]*?<\/thinking>/g, " ")
  text = text.replace(/<[^>]+>/g, " ")
  text = text.replace(/^[ \t]{4}[^\n]*$/gm, "")
  text = text.replace(/`([^`\n]{21,})`/g, " ")
  text = text.replace(/`([^`\n]*)`/g, "$1")
  text = text.replace(/^#{1,6}[ \t]*/gm, "")
  text = text.replace(/^[ \t]*>[ \t]?/gm, "")
  text = text.replace(/^[ \t]*[-*+][ \t]+/gm, "")
  text = text.replace(/^[ \t]*\d+[.)][ \t]+/gm, "")
  text = text.replace(/^[ \t]*[-*_]{3,}[ \t]*$/gm, "")
  text = text.replace(/\*\*|__|~~/g, "")
  text = text.replace(/\*/g, "")
  text = text.replace(/\breq_[A-Za-z0-9_-]+\b/g, "")
  text = text.replace(/\p{Extended_Pictographic}|\uFE0F|\u200D/g, " ")
  text = text.replace(/[\u2500-\u259F]+/g, " ")
  text = text.replace(/([.!?])[)\]}>"']+/g, "$1")
  text = text.replace(/\S*(?:&[\w-]+=|%[0-9A-Fa-f]{2})\S*/g, " ")
  return text.replace(/\s+/g, " ").trim()
}

function speakableText(raw: string, maxChars: number): string {
  const text = filterSpeech(raw)
  if (!text) return ""
  return text.length > maxChars ? `${text.slice(0, maxChars).trimEnd()}...` : text
}

/** Шаг закончился: текст его ответа — в плеер; перед задачей сессия гарантированно есть в списке. */
async function speakStep(
  ctx: PluginContext,
  sessions: Sessions,
  sessionID: string,
  messageID: string,
  directory: string,
): Promise<void> {
  if (!messageID) return
  const root = await sessions.resolve(ctx, sessionID, directory)
  sessions.register(root, sessions.directory(root) || directory)
  const message = await findMessage(ctx, sessionID, messageID)
  if (!message) {
    log(`шаг ${messageID}: сообщения нет в контексте, речь пропущена`)
    return
  }
  if (message.summary === true) return
  const voice = readVoice()
  if (!voice.speak) {
    log(`шаг ${messageID}: ${voice.reason}`)
    return
  }
  const text = speakableText(messageText(message), voice.maxChars)
  if (!text) return
  enqueue(root, sessions.directory(root) || directory, text, voice, `step:${messageID}`)
}

export default Plugin.define({
  id: "tts-player",
  setup(rawCtx) {
    const ctx = rawCtx as unknown as PluginContext
    const sessions = new Sessions()
    const controller = new AbortController()
    if (runtimeBase() === null) {
      log("нет каталога сеанса ($XDG_RUNTIME_DIR/$TMPDIR) — плагин молчит")
      return
    }
    cleanMarkers()
    log(`setup pid=${process.pid}`)
    void (async () => {
      for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
        try {
          const data = event.data ?? {}
          if (event.type === "session.created") {
            const info = data as SessionInfo
            const id = sessionIDOf(data)
            if (!id) continue
            const directory = directoryOf(data, event)
            if (typeof info.parentID === "string") {
              sessions.seed(id, info.parentID, directory)
              continue
            }
            sessions.register(id, directory)
          } else if (event.type === "session.deleted") {
            const id = sessionIDOf(data.info) || sessionIDOf(data) || (typeof data.sessionID === "string" ? data.sessionID : "")
            if (id) removeSession(id)
          } else if (event.type === "session.step.ended" || event.type === "session.step.failed") {
            const sessionID = typeof data.sessionID === "string" ? data.sessionID : ""
            const messageID = typeof data.assistantMessageID === "string" ? data.assistantMessageID : ""
            if (!sessionID) continue
            await speakStep(ctx, sessions, sessionID, messageID, event.location?.directory ?? "")
          }
        } catch (error) {
          log(`ошибка на ${event.type}: ${String(error)}`)
        }
      }
    })()
    return () => controller.abort()
  },
})
