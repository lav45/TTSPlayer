---
type: Integration
title: "Плагин OpenCode"
description: "Плагин OpenCode: сессии, вкладки TUI и речь ответов уходят в API плеера по сети"
sources:
  - resource: ../../../integrations/opencode/tts-player/README.md
  - resource: ../../../integrations/opencode/tts-player/index.ts
  - resource: ../../../integrations/opencode/tts-player/player.ts
  - resource: ../../../integrations/opencode/tts-player/tui.ts
verified: 2026-12-18T23:58:29Z
---

# Плагин OpenCode

Каталог `integrations/opencode/tts-player` — плагин OpenCode, который озвучивает ответы ассистента так же, как хуки
[Claude Code](claude-code-hooks.md). Ставится ссылкой в `~/.config/opencode/plugins/tts-player`. Состояние и журнал — в
`$XDG_RUNTIME_DIR/tts-player-opencode/` (`plugin.log`, `seen/`, `tabs-seen.json`).

## Адрес плеера

`player.ts`: переменная `TTS_PLAYER_URL`; без неё `listen_host` и `listen_port` из `settings.json` плеера на этой машине
(`0.0.0.0` и `::` — это `127.0.0.1`); без файла `http://127.0.0.1:8737`. Адрес читается на каждый запрос. Запросы (POST,
таймаут 5 с) уходят по одному, в порядке вызовов; сбой — строка в `plugin.log`, речь пропускается.

## Серверный плагин (index.ts)

- `session.created` — `POST /session` `add` и `select`; сессии субагентов (с `parentID`) в список не попадают, их текст
  уходит в корневую сессию.
- `session.inbox.enqueued` с записью `user` — `select` корневой сессии.
- `session.step.ended`, `session.step.failed` — текст assistant-сообщения шага из `ctx.session.context` очищается
  (markdown, код, ссылки, служебные блоки) и уходит `POST /speak` с `session_id`, `cwd`, `text`; голос не передаётся,
  плеер озвучивает своим. Повтор того же шага отсекается маркером в `seen/` (открытие с O_EXCL).
- `session.deleted` — `session remove`.
- Вкладки TUI: плагин следит за `~/.local/state/opencode/<канал>/tui/tabs.json`: новая вкладка — `add`, закрытая —
  `remove`; закрытые без плагина убираются по `tabs-seen.json`.
- Речь не отправляется, если в `~/.claude-tts/config.json` этой машины режим не `queue` или `muted` = true; файла нет —
  отправляется. Предел длины — `max_chars` активной персоны, по умолчанию 10000.

## Плагин TUI (tui.ts)

Работает в самом TUI и сверяет `ui.tabs.list()` каждые 300 мс: открытая вкладка — `session add` с каталогом сессии,
закрытая — `session remove`, выход из TUI — `remove` всех его вкладок (выход ждёт отправки). Повтор запросов серверного
плагина безвреден: `add` и `remove` идемпотентны.

При отжатой кнопке автоперехода плеер `select` не выполняет.
