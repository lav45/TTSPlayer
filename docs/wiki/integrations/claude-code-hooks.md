---
type: Integration
title: "Хуки Claude Code"
description: "Шесть событий Claude Code, которые обрабатывает tts-player-hook, и запись хуков в settings.json"
sources:
  - resource: ../../../bin/tts-player-hook
  - resource: ../../../tts_player/hook_command.py
  - resource: ../../../tts_player/claude_settings.py
  - resource: ../../../tests/test_claude_settings.py
verified: 2026-12-19T12:42:15Z
---

# Хуки Claude Code

Хуки зовут `tts-player-hook <событие>` (`bin/tts-player-hook`, Python из файла `.python` в корне репозитория, без него
`python3`); JSON хука приходит на stdin. Логика — в `tts_player/hook_command.py`, только стандартная библиотека и лёгкие
модули плеера. С плеером хук говорит только через его API. Речь делает `claude-tts` ([связь с
claude-code-tts](claude-code-tts.md)).

## События

| Событие Claude Code | Аргумент        | Таймаут, с | async | matcher           |
|---------------------|-----------------|------------|-------|-------------------|
| SessionStart        | `start`         | 5          | нет   | нет               |
| SessionEnd          | `end`           | 5          | нет   | нет               |
| Stop                | `stop`          | 180        | да    | `*`               |
| PostToolUse         | `post-tool-use` | 30         | да    | `*`               |
| PreToolUse          | `pre-tool-use`  | 30         | да    | `AskUserQuestion` |
| UserPromptSubmit    | `prompt`        | 5          | да    | `*`               |

- `start` — гейт режима: если `mode` в `~/.claude-tts/config.json` не `queue` (нет файла, нет поля, файл нечитаем —
  `direct`), в `hook.log` одна строка, код 0, ничего не запускается. Иначе: демона claude-tts запускает
  `claude-tts daemon start`, если PID из `~/.claude-tts/daemon.pid` не жив или чужой; плеер запускает
  `tts-player --tray` отвязанным процессом (вывод в `player.log`) и ждёт ответа `/health` до 20 с; затем `session add`.
  Нет `claude-tts` в PATH, нет `session_id` или `cwd`, плеер не ответил — код 1.
- `end` — `session clear` при `reason` = `clear` (/clear), иначе `session remove`; но если та же сессия открыта в другом
  живом процессе Claude Code (реестр `~/.claude/sessions/<pid>.json`, кроме предков хука), сессия не убирается.
- `stop`, `post-tool-use` — `claude-tts speak --from-hook --hook-type stop|post_tool_use`: вход хука как есть, stdout и
  код `claude-tts` становятся stdout и кодом хука. В окружении `CLAUDE_TTS_SESSION` (UUID сессии) и
  `CLAUDE_TTS_PLAYER_URL` (адрес API плеера: `claude-tts speak` отдаёт задачу плееру, не демону).
- `pre-tool-use` (вопрос AskUserQuestion) — та же промежуточная речь до показа вопроса, затем `claude-tts speak` с
  текстом вопросов и вариантов («Вопрос? Варианты: А, Б.»). Перед этим хук ждёт до 10 с, пока в transcript появится
  строка с `tool_use_id`; не дождался — речь отдаётся как есть.
- `prompt` — `claude-tts handy tone-context` (хук async: его stdout в контекст запроса не попадает) и отвязанный
  процесс, который решает, введён ли запрос пользователем (поле `source`, иначе запись в transcript до 3 с, иначе начало
  текста служебных сообщений); если введён — `session select`. Ответ пользователя на вопрос агента (`post-tool-use` с
  `tool_name` = AskUserQuestion) тоже выбирает сессию.

Гейт сессии у `stop`, `post-tool-use`, `pre-tool-use`, `prompt`: нет `session_id` или сессии нет в списке плеера — выход
0 молча. stdout `start` и `end` пуст; строки состояния — в `<runtime>/tts-player/hook.log`, ошибки — в stderr.

## Запись в settings.json

`tts_player/claude_settings.py` (зовёт install.sh) вписывает в `~/.claude/settings.json` по одной записи на каждое
событие из таблицы; команда хука — абсолютный путь аргументом: `tts-player-hook` у плеера, `bin/claude-code-hook` у роли
server ([install.sh server](../install/install-script.md#роль-server)); шесть событий и их аргументы у обоих одни.
`--remove [<имя хука>]` (uninstall.sh) убирает только хуки, в команде которых есть имя: без него `tts-player-hook`,
`--remove claude-code-hook` — хуки сервера. Прежние записи озвучки (`tts-player-hook`, `claude-code-hook`, скрипты
установщика claude-tts, `claude-tts speak --from-hook`, `claude-tts supersede --from-hook`, `tts-gate.sh`) заменяются;
чужие хуки и остальные ключи не меняются. Перед записью — копия `settings.json.bak-<дата время>`, запись атомарная,
права файла сохраняются. В stdout — что сделано, с именем хука: «хуки claude-code-hook вписаны в …», «хуков
tts-player-hook в … нет».
