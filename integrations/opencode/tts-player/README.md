# Плагин OpenCode для TTS Player

Плагин слушает события сервера OpenCode и вкладки TUI и отправляет сессии и ответы ассистента на сервер TTS по его HTTP
API (маршруты К2: `/sessions`, `/sessions/{id}/select`, `/sessions/{id}/messages`). Сервер может работать и на другой
машине.

## Адрес сервера

- `TTS_SERVER_URL` — адрес сервера, например `http://192.168.1.5:8737`;
- без переменной — `http://127.0.0.1:8737` (порт сервера по умолчанию).

Адрес читается на каждый запрос. Переменная `TTS_SERVER_URL` нужна в окружении процесса OpenCode.

## Установка

Ссылкой из этого каталога (OpenCode подхватывает плагины без перезапуска):

```bash
mkdir -p ~/.config/opencode/plugins
ln -sfn "$(git -C /path/to/TTSPlayer rev-parse --show-toplevel)/integrations/opencode/tts-player" \
    ~/.config/opencode/plugins/tts-player
```

После установки в журнале плагина появляется строка `setup`:

```bash
tail -f "$XDG_RUNTIME_DIR/tts-player-opencode/plugin.log"
```

## Что делает

- `session.created` — `POST /sessions` (`session_id`, `cwd`, `harness: "opencode"`), затем `POST /sessions/{id}/select`.
  Дочерние сессии субагентов в список не добавляются, их текст уходит в корневую сессию.
- `session.inbox.enqueued` с записью пользователя (`item.type` = `user`: в сессии ввели текст) — `select` корневой
  сессии, как хук `UserPromptSubmit` Claude Code.
- `session.step.ended` (и `session.step.failed`) — берёт из `ctx.session.context` текст assistant-сообщения шага,
  выбрасывает markdown, код, ссылки и служебные блоки (те же правила, что у фильтра `claude-tts`) и шлёт
  `POST /sessions/{id}/messages` с `text` и `kind: "reply"`. Голос плагин не шлёт.
- `session.deleted` — `DELETE /sessions/{id}`.
- Вкладки TUI — то же, что список сессий сервера. Открытые вкладки TUI хранит в
  `~/.local/state/opencode/<канал>/tui/tabs.json`, а `/clear` и ctrl+w только закрывают вкладку и серверу OpenCode
  ничего не сообщают. Плагин следит за файлом: новая вкладка — `POST /sessions`, закрытая — `DELETE /sessions/{id}` (для
  сервера TTS это конец сессии, как `session clear` Claude Code). Сессии, закрытые, пока плагин не работал, убираются со
  старта по списку `$XDG_RUNTIME_DIR/tts-player-opencode/tabs-seen.json`. Файл виден, только если сервер OpenCode
  работает на той же машине, что и TUI.
- Плагин TUI (`tui.ts`: OpenCode берёт его из того же каталога, отдельной установки нет) работает в самом TUI и видит
  вкладки напрямую, где бы ни был сервер OpenCode: открытая вкладка (и восстановленные при запуске) — открытие сессии,
  закрытая (`/clear`, ctrl+w) — `DELETE`, выход из TUI (`/exit`) — `DELETE` всех его вкладок, как SessionEnd Claude
  Code; выход ждёт, пока запросы уйдут. Повтор того же запроса от серверного плагина серверу безвреден. Строки плагина
  TUI в `plugin.log` начинаются с `TUI:` или помечены `(TUI: …)`.

Речь не отправляется, если в `~/.claude-tts/config.json` этой машины `claude-tts` не в режиме `queue` или включён
`muted` (файла нет — отправляется, предел длины 10000 знаков). Сервер не отвечает — строка в `plugin.log`, речь
пропускается; запросы уходят по одному, в порядке событий, таймаут запроса 5 с. Повторная обработка одного шага двумя
экземплярами плагина отсекается маркером в `$XDG_RUNTIME_DIR/tts-player-opencode/seen/` (ключ — id сообщения).
