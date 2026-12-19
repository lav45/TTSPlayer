---
type: Integration
title: "Плагин OpenCode"
description: "Плагин OpenCode: сессии, вкладки TUI и речь ответов уходят на сервер по К2"
sources:
  - resource: ../../../integrations/opencode/tts-player/README.md
  - resource: ../../../integrations/opencode/tts-player/index.ts
  - resource: ../../../integrations/opencode/tts-player/player.ts
  - resource: ../../../integrations/opencode/tts-player/tui.ts
verified: 2026-12-19T10:33:18Z
---

# Плагин OpenCode

Каталог `integrations/opencode/tts-player` — плагин OpenCode, который озвучивает ответы ассистента так же, как хуки
[Claude Code](claude-code-hooks.md). Ставится ссылкой в `~/.config/opencode/plugins/tts-player`. Состояние и журнал — в
`$XDG_RUNTIME_DIR/tts-player-opencode/` (`plugin.log`, `seen/`, `tabs-seen.json`).

## Адрес сервера

`player.ts`: переменная `TTS_SERVER_URL`, без неё `http://127.0.0.1:8737`; `settings.json` плеера плагин не читает.
Адрес читается на каждый запрос. Запросы (таймаут 5 с) уходят по одному, в порядке вызовов; сбой — строка в
`plugin.log`, плагин работает дальше. Маршруты — [К2 сервера](../modules/server.md).

## Серверный плагин (index.ts)

- `session.created` — `POST /sessions` (`session_id`, `cwd`, `harness: "opencode"`) и `POST /sessions/{id}/select`;
  сессии субагентов (с `parentID`) в список не попадают, их текст уходит в корневую сессию.
- `session.inbox.enqueued` с записью `user` — `select` корневой сессии.
- `session.step.ended`, `session.step.failed` — текст assistant-сообщения шага из `ctx.session.context` очищается
  (markdown, код, ссылки, служебные блоки) и уходит `POST /sessions/{id}/messages` с `text` и `kind: "reply"`; голос не
  передаётся. Перед этим корневая сессия открывается `POST /sessions`. Повтор того же шага отсекается маркером в `seen/`
  (открытие с O_EXCL).
- `session.deleted` — `DELETE /sessions/{id}`.
- Вкладки TUI: плагин следит за `~/.local/state/opencode/<канал>/tui/tabs.json`: новая вкладка — `POST /sessions`,
  закрытая — `DELETE /sessions/{id}`; закрытые без плагина убираются по `tabs-seen.json`.
- Речь не отправляется, если в `~/.claude-tts/config.json` этой машины режим не `queue` или `muted` = true; файла нет —
  отправляется. Предел длины — `max_chars` активной персоны, по умолчанию 10000.

## Плагин TUI (tui.ts)

Работает в самом TUI и сверяет `ui.tabs.list()` каждые 300 мс: открытая вкладка — `POST /sessions` с каталогом сессии,
закрытая — `DELETE /sessions/{id}`, выход из TUI — `DELETE` всех его вкладок (выход ждёт отправки). Повтор запросов
серверного плагина безвреден: открытие и закрытие сессии идемпотентны.

