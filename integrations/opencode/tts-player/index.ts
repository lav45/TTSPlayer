/**
 * Плагин OpenCode: ответы OpenCode озвучиваются в TTS Player так же, как ответы Claude Code.
 *
 * Claude Code зовёт `tts-player-hook stop|post-tool-use` на события хуков. У OpenCode таких хуков нет, зато есть поток
 * событий сервера: на каждое завершение шага (`session.step.ended`) здесь берётся текст ответа ассистента из
 * `ctx.session.context` и уходит по сети в плеер: POST /speak на адрес, который плеер слушает (настройки плеера
 * listen_host/listen_port, tts_player/net_intake.py). Плеер может быть и на другой машине: адрес задаёт переменная
 * TTS_PLAYER_URL (http://host:port), без неё — адрес из settings.json плеера на этой машине. Дальше всё делает плеер:
 * кладёт задачу в свою очередь хука, хранит текст, отдаёт демону (голос — текущий голос плеера), делит на предложения.
 *
 * Сессии: список плеера повторяет вкладки TUI OpenCode. Вкладки TUI хранит сам TUI в
 * <state>/opencode/<канал>/tui/tabs.json, и `/clear` (как и ctrl+w) только закрывает вкладку: события сервера о ней
 * молчат. Поэтому плагин следит за файлом вкладок: вкладка открылась — `session add`, закрылась — `session remove`,
 * тот же конец сессии, что у `session clear` Claude Code; запросы сессий — POST /session. Набор вкладок прошлого запуска плагина лежит в
 * tabs-seen.json: закрытые, пока плагин не работал, тоже убираются со старта. `session.created` добавляет сессию
 * сразу (вкладка появляется шагом позже), `session.deleted` убирает. Дочерние сессии субагентов в
 * список не попадают — их текст уходит в корневую сессию, как хук субагента в Claude Code. Активной плагин просит
 * сделать (`session select`) новую сессию (`session.created`) и сессию, в которой ввели текст (`session.inbox.enqueued`
 * с записью пользователя, как хук UserPromptSubmit в Claude Code); выполняет просьбу плеер только при нажатой ⏩,
 * при отжатой папку открывает щелчок.
 *
 * Запросы к плееру уходят по одному, в порядке событий: remove закрытой вкладки не обгонит add той же сессии. Плеер
 * недоступен — строка в журнал, речь пропускается. Повторный забор того же текста (плагин загружен дважды, шаг пришёл в
 * два экземпляра) отсекает маркер `seen/` — файл открывается с O_EXCL, побеждает один.
 */
import { randomBytes } from "node:crypto"
import {
  closeSync,
  mkdirSync,
  openSync,
  readFileSync,
  readdirSync,
  renameSync,
  statSync,
  unlinkSync,
  watch,
  writeFileSync,
} from "node:fs"
import { homedir, tmpdir } from "node:os"
import { dirname, join } from "node:path"

import { Plugin } from "@opencode/plugin"

const APP_DIR = "tts-player"
const PLAYER_SETTINGS_FILE = "settings.json"
const DEFAULT_LISTEN_HOST = "127.0.0.1"
const DEFAULT_LISTEN_PORT = 8737
const REQUEST_TIMEOUT_MS = 5000
const STATE_DIR = "tts-player-opencode"
const TABS_FILE = "tabs.json"
const TABS_SEEN_FILE = "tabs-seen.json"
const TABS_DEBOUNCE_MS = 50
const TABS_RECHECK_MS = 1000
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
  maxChars: number
}

/** Состояние плагина (журнал, маркеры, вкладки): $XDG_RUNTIME_DIR, на macOS $TMPDIR, иначе временный каталог. */
function runtimeBase(): string {
  if (process.env.XDG_RUNTIME_DIR) return process.env.XDG_RUNTIME_DIR
  return tmpdir()
}

function stateDir(): string | null {
  return join(runtimeBase(), STATE_DIR)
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
function playerUrl(): string | null {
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
function post(path: string, body: Record<string, unknown>, what: string): Promise<void> {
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

/** Каталог состояния TUI OpenCode: $XDG_STATE_HOME (~/.local/state) + opencode. */
function openCodeStateDir(): string {
  return join(process.env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "opencode")
}

/**
 * Файл вкладок TUI OpenCode: <state>/opencode/<канал>/tui/tabs.json (канал выпуска — latest, beta; берётся
 * менявшийся последним). Нет ни одного — null.
 */
function tabsFile(): string | null {
  const root = openCodeStateDir()
  let newest: { path: string; mtime: number } | null = null
  try {
    for (const entry of readdirSync(root, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue
      const path = join(root, entry.name, "tui", TABS_FILE)
      try {
        const mtime = statSync(path).mtimeMs
        if (newest === null || mtime > newest.mtime) newest = { path, mtime }
      } catch {
        // канал без TUI
      }
    }
  } catch {
    return null
  }
  return newest?.path ?? null
}

interface TabsState {
  tabs?: { sessionID?: string }[]
}

interface TabsDocument {
  global?: TabsState
  cwd?: Record<string, TabsState>
}

/**
 * Открытые вкладки: sessionID → каталог сессии (у вкладок глобальной области каталога нет — пусто). Файла нет,
 * он недописан или битый — null: состояние неизвестно, менять нечего.
 */
function readTabs(path: string): Map<string, string> | null {
  let document: TabsDocument
  try {
    document = JSON.parse(readFileSync(path, "utf8")) as TabsDocument
  } catch {
    return null
  }
  if (typeof document !== "object" || document === null) return null
  const tabs = new Map<string, string>()
  const collect = (state: TabsState | undefined, directory: string): void => {
    for (const tab of Array.isArray(state?.tabs) ? state.tabs : []) {
      const id = typeof tab?.sessionID === "string" ? tab.sessionID : ""
      if (id && id !== "dummy") tabs.set(id, directory)
    }
  }
  collect(document.global, "")
  if (typeof document.cwd === "object" && document.cwd !== null) {
    for (const [directory, state] of Object.entries(document.cwd)) collect(state, directory)
  }
  return tabs
}

/** Вкладки, которые плагин видел в прошлый раз: закрытые без него сессии убираются со старта. */
function readSeenTabs(): string[] {
  const dir = stateDir()
  if (dir === null) return []
  try {
    const value = JSON.parse(readFileSync(join(dir, TABS_SEEN_FILE), "utf8"))
    return Array.isArray(value) ? value.filter((id: unknown): id is string => typeof id === "string") : []
  } catch {
    return []
  }
}

function writeSeenTabs(ids: string[]): void {
  const dir = stateDir()
  if (dir === null) return
  try {
    writeAtomic(dir, TABS_SEEN_FILE, JSON.stringify([...ids].sort()))
  } catch (error) {
    log(`вкладки: ${TABS_SEEN_FILE} не записан: ${String(error)}`)
  }
}

/** Наблюдение за каталогом вкладок: TUI пишет временный файл и rename, поэтому смотрим за каталогом. */
function watchTabs(path: string, onChange: () => void): ReturnType<typeof watch> | null {
  let timer: ReturnType<typeof setTimeout> | undefined
  try {
    const watcher = watch(dirname(path), (_event, name) => {
      if (name !== null && name !== TABS_FILE) return
      if (timer !== undefined) clearTimeout(timer)
      timer = setTimeout(onChange, TABS_DEBOUNCE_MS)
    })
    watcher.on("error", (error) => log(`вкладки ${path}: наблюдение сломалось: ${String(error)}`))
    return watcher
  } catch (error) {
    log(`вкладки ${path}: наблюдение не включено: ${String(error)}`)
    return null
  }
}

/** Запись файла атомарно: *.tmp рядом, затем rename; полузаписанного плеер не увидит. */
function writeAtomic(dir: string, name: string, data: string): void {
  mkdirSync(dir, { recursive: true })
  const tmp = join(dir, `.${name}.${randomBytes(4).toString("hex")}.tmp`)
  writeFileSync(tmp, data)
  renameSync(tmp, join(dir, name))
}

/** Запрос `tts-player session add` (контракт (14)) через POST /session; add идемпотентен (повторный — no-op). */
function addSession(sessionID: string, directory: string): void {
  void post("/session", { op: "add", session: sessionID, cwd: directory }, `session add ${sessionID} ${directory}`)
}

/** Запрос `tts-player session select` через POST /session: открыть сессию; при отжатой ⏩ плеер его не выполняет. */
function selectSession(sessionID: string): void {
  void post("/session", { op: "select", session: sessionID }, `session select ${sessionID}`)
}

function removeSession(sessionID: string): void {
  void post("/session", { op: "remove", session: sessionID }, `session remove ${sessionID}`)
}

/**
 * Озвучивать ли и сколько знаков: ~/.claude-tts/config.json на этой машине; режим не queue или muted — речи нет, как у
 * хука. Файла нет (плеер на другой машине, claude-tts здесь не стоит) — говорим, предел по умолчанию. Голос плагин не
 * шлёт: задачу без persona плеер озвучивает своим текущим голосом.
 */
function readVoice(): Voice {
  const silent = (reason: string): Voice => ({ speak: false, reason, maxChars: DEFAULT_MAX_CHARS })
  let config: Record<string, any>
  try {
    config = JSON.parse(readFileSync(join(homedir(), ".claude-tts", "config.json"), "utf8"))
  } catch (error) {
    if ((error as { code?: string })?.code === "ENOENT") {
      return { speak: true, reason: "", maxChars: DEFAULT_MAX_CHARS }
    }
    return silent(`config.json не читается: ${String(error)}`)
  }
  if (config?.mode !== "queue") return silent(`режим claude-tts ${config?.mode ?? "direct"}, плеер не участвует`)
  if (config?.muted === true) return silent("озвучка выключена (muted)")
  const persona = typeof config.active_persona === "string" ? config.active_persona : ""
  const settings = persona && config.personas ? config.personas[persona] : undefined
  const maxChars = typeof settings?.max_chars === "number" && settings.max_chars > 0
    ? settings.max_chars
    : DEFAULT_MAX_CHARS
  return { speak: true, reason: "", maxChars }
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

/**
 * Задача в плеер: POST /speak с cwd — плеер сначала добавит сессию (если её ещё нет), затем возьмёт задачу; голос
 * выбирает плеер. Маркер отсекает второй экземпляр плагина на том же шаге.
 */
function enqueue(sessionID: string, directory: string, text: string, marker: string): void {
  if (!claim(marker)) return
  const task: Record<string, unknown> = {
    id: randomBytes(8).toString("hex"),
    timestamp: Date.now() / 1000,
    session_id: sessionID,
    text,
  }
  if (directory) task.cwd = directory
  void post("/speak", task, `enqueue ${sessionID} ${text.length} chars: ${text.slice(0, 80)}`)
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

  /** Вкладка открыта (в том числе снова): сессия — в список. Каталог из вкладки, иначе у сервера. */
  async adopt(ctx: PluginContext, sessionID: string, directory: string): Promise<void> {
    if (this.registered.has(sessionID)) return
    const known = directory || this.directory(sessionID)
    if (known) {
      this.register(sessionID, known)
      return
    }
    const info = await this.get(ctx, sessionID)
    this.register(sessionID, directoryOf(info, { type: "" }))
  }

  /** Вкладка закрыта: сессия может вернуться (её открыли снова, шаг фоновой работы) — register добавит опять. */
  forget(sessionID: string): void {
    this.registered.delete(sessionID)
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
  enqueue(root, sessions.directory(root) || directory, text, `step:${messageID}`)
}

export default Plugin.define({
  id: "tts-player",
  setup(rawCtx) {
    const ctx = rawCtx as unknown as PluginContext
    const sessions = new Sessions()
    const controller = new AbortController()
    cleanMarkers()

    const knownTabs = new Map<string, string>()
    let trackedTabs: string | null = null
    let tabsChecked = 0
    let tabsWatcher: ReturnType<typeof watch> | null = null

    /** Сверка вкладок TUI со списком плеера: закрытая вкладка — remove, новая — add. */
    const adoptTabs = (path: string): void => {
      const current = readTabs(path)
      if (current === null) return
      const closed = [...knownTabs.keys()].filter((id) => !current.has(id))
      const opened = [...current].filter(([id]) => !knownTabs.has(id))
      if (closed.length === 0 && opened.length === 0) return
      for (const id of closed) {
        sessions.forget(id)
        removeSession(id)
        log(`вкладка закрыта: ${id}`)
      }
      for (const [id, directory] of opened) {
        void sessions.adopt(ctx, id, directory)
      }
      knownTabs.clear()
      for (const [id, directory] of current) knownTabs.set(id, directory)
      writeSeenTabs([...current.keys()])
    }

    /** Включить наблюдение, когда TUI создал файл вкладок; дальше — запасная сверка по событиям. */
    const trackTabs = (): void => {
      if (trackedTabs === null) {
        const path = tabsFile()
        if (path === null) return
        trackedTabs = path
        for (const id of readSeenTabs()) knownTabs.set(id, "")
        log(`вкладки ${path}`)
        adoptTabs(path)
        tabsWatcher = watchTabs(path, () => adoptTabs(path))
        return
      }
      const now = Date.now()
      if (now - tabsChecked < TABS_RECHECK_MS) return
      tabsChecked = now
      adoptTabs(trackedTabs)
    }

    log(`setup pid=${process.pid} player=${playerUrl() ?? "не слушает сеть"}`)
    trackTabs()
    void (async () => {
      for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
        try {
          trackTabs()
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
            selectSession(id)
          } else if (event.type === "session.inbox.enqueued") {
            const item = data.item as { type?: unknown } | undefined
            const sessionID = typeof data.sessionID === "string" ? data.sessionID : ""
            if (item?.type !== "user" || !sessionID) continue
            const directory = event.location?.directory ?? ""
            const root = await sessions.resolve(ctx, sessionID, directory)
            sessions.register(root, sessions.directory(root) || directory)
            selectSession(root)
          } else if (event.type === "session.deleted") {
            const id = sessionIDOf(data.info) || sessionIDOf(data) || (typeof data.sessionID === "string" ? data.sessionID : "")
            if (id) {
              sessions.forget(id)
              removeSession(id)
            }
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
    return () => {
      controller.abort()
      tabsWatcher?.close()
    }
  },
})
