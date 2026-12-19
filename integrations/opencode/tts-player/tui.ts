/**
 * Плагин TUI OpenCode: список сессий сервера повторяет вкладки этого TUI, где бы ни работал сервер OpenCode.
 *
 * Серверный плагин (index.ts) видит вкладки только через файл tabs.json на своей машине, а выход из TUI не видит вовсе:
 * сервер (`opencode serve --service`) работает дальше. Этот плагин работает в самом TUI (OpenCode берёт его из модуля
 * `tui` каталога плагина) и сверяет вкладки (`ui.tabs.list()`) со списком отправленного:
 * - вкладка открылась (в том числе при запуске TUI, который восстанавливает вкладки) — `session add` с каталогом сессии;
 *   каталог ещё не загружен — сессия ждёт следующей сверки;
 * - вкладка закрылась (`/clear`, ctrl+w) — `session remove`, как `session clear` Claude Code на `/clear`;
 * - выход из TUI (выгрузка плагина) — `session remove` всех его вкладок, как хук SessionEnd Claude Code; выход ждёт,
 *   пока запросы уйдут.
 * Повтор запроса от серверного плагина (та же вкладка через tabs.json) серверу безвреден: add и remove идемпотентны.
 */
import { Plugin } from "@opencode/plugin/tui"

import { addSession, log, removeSession } from "./player.ts"

const TABS_CHECK_MS = 300

interface TuiTab {
  sessionID?: string
}

/** Часть контекста плагина TUI (v2), которой пользуется плагин; проверена на OpenCode 2.5.1. */
interface TuiContext {
  data: {
    session: {
      get(sessionID: string): { location?: { directory?: string } } | undefined
    }
  }
  ui: {
    tabs: {
      list(): TuiTab[]
    }
  }
}

export default Plugin.define({
  id: "tts-player-tui",
  setup(raw: unknown) {
    const ctx = raw as TuiContext
    const listed = new Set<string>()

    const sync = (): void => {
      const open = new Set<string>()
      for (const tab of ctx.ui.tabs.list()) {
        if (typeof tab.sessionID === "string" && tab.sessionID) open.add(tab.sessionID)
      }
      for (const id of [...listed]) {
        if (open.has(id)) continue
        listed.delete(id)
        void removeSession(id, "TUI: вкладка закрыта")
      }
      for (const id of open) {
        if (listed.has(id)) continue
        const directory = ctx.data.session.get(id)?.location?.directory ?? ""
        if (!directory) continue
        listed.add(id)
        void addSession(id, directory, "TUI: вкладка открыта")
      }
    }

    const check = (): void => {
      try {
        sync()
      } catch (error) {
        log(`TUI: сверка вкладок: ${String(error)}`)
      }
    }

    log(`TUI: setup pid=${process.pid}`)
    check()
    const timer = setInterval(check, TABS_CHECK_MS)
    return async () => {
      clearInterval(timer)
      const ids = [...listed]
      listed.clear()
      log(`TUI: выход, вкладок: ${ids.length}`)
      await Promise.all(ids.map((id) => removeSession(id, "TUI: выход")))
    }
  },
})
