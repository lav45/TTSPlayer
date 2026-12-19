---
type: Integration
title: "Хук claude-code-hook"
description: "bin/claude-code-hook: JSON хука Claude Code уходит на сервер по К1 фоновым curl с повторами, журнал hook.log; запись хуков в settings.json"
sources:
  - resource: ../../../bin/claude-code-hook
  - resource: ../../../tests/test_claude_code_hook.py
  - resource: ../../../tts_player/claude_settings.py
  - resource: ../../../tests/test_claude_settings.py
verified: 2026-12-19T18:17:52Z
---

# Хук claude-code-hook

`bin/claude-code-hook <событие>` отдаёт серверу JSON хука Claude Code как есть (stdin) запросом
`POST <адрес>/claude-code/<событие>` (К1, [приём хуков на сервере](../modules/server/claude-code-hooks.md)). События:
`start`, `end`, `prompt`, `stop`, `pre-tool-use`, `post-tool-use`. Только bash и curl.

## Адрес

`TTS_SERVER_URL` из файла `.env` рядом с настоящим файлом скрипта (симлинк раскрывается `readlink -f`), иначе
`http://127.0.0.1:8737`. Файл разбирается построчно: берётся только ключ `TTS_SERVER_URL`, остальное пропускается,
значения не исполняются. `bin/.env` в `.gitignore`; `install.sh server` пишет его по адресу и порту из `server/.env`,
если его нет ([роль server](../install/install-script.md#роль-server)).

## Доставка

Скрипт читает stdin во временный файл (`mktemp`), запускает в фоне отдельный процесс и сразу выходит с кодом 0 — Claude
Code не ждёт сервер. Фоновый процесс не держит stdin, stdout и stderr хука открытыми, игнорирует SIGHUP и сам удаляет
файл тела по окончании.

Запрос: `curl -sS --fail --max-time 2 --retry 3 --retry-connrefused`, тело — файл как есть (`--data-binary`). Повторы
идут и при закрытом порте, поэтому сервер, поднявшийся через секунду после вызова, запрос получает; ответ 4xx и сбой
после повторов — сбой доставки.

## Журнал

`${XDG_STATE_HOME:-~/.local/state}/tts/hook.log`, строка `<время> <событие>: <причина>`:

- сбой доставки после повторов — код curl и его сообщение;
- вызов без события или с неизвестным — причина; запрос не уходит, stdin вычитывается. Событие в строке — в кавычках
  оболочки (`%q`) и не длиннее 40 символов: перевод строки в нём не подделает строку журнала.

Код выхода всегда 0: скрипт без `set -e`, недоступный журнал или временный каталог (сбой `mkdir`, `mktemp`) и незаданный
`HOME` (`${HOME-}` при `set -u`) выход не меняют; нет временного файла — строка в журнале, запрос не уходит.

Тест `tests/test_claude_code_hook.py` поднимает заглушку сервера на `http.server` в процессе теста и копирует скрипт во
временный каталог со своим `.env`; настоящий `bin/.env` и порт 8737 не затрагиваются; адрес по умолчанию проверяется
подменой `curl` в `PATH`.

## Запись в settings.json

`tts_player/claude_settings.py` (зовёт [install.sh server](../install/install-script.md#роль-server)) вписывает в
`~/.claude/settings.json` по одной записи на каждое событие; команда — абсолютный путь к `bin/claude-code-hook` и
аргумент события:

| Событие Claude Code | Аргумент        | Таймаут, с | async | matcher           |
|---------------------|-----------------|------------|-------|-------------------|
| SessionStart        | `start`         | 5          | нет   | нет               |
| SessionEnd          | `end`           | 5          | нет   | нет               |
| Stop                | `stop`          | 180        | да    | `*`               |
| PostToolUse         | `post-tool-use` | 30         | да    | `*`               |
| PreToolUse          | `pre-tool-use`  | 30         | да    | `AskUserQuestion` |
| UserPromptSubmit    | `prompt`        | 5          | да    | `*`               |

`PreToolUse` — только вопрос `AskUserQuestion`: его `PostToolUse` приходит после ответа, а текст перед вопросом нужен до
него. `UserPromptSubmit` — async: чат не ждёт хук и не видит его ошибок.

Прежние записи озвучки заменяются: `claude-code-hook` (в том числе из другого клона), хук прежнего плеера
`tts-player-hook`, скрипты установщика claude-tts, `claude-tts speak --from-hook`, `claude-tts supersede --from-hook`,
`tts-gate.sh`. Хук в записи вместе с чужими хуками убирается из неё один; чужие хуки и остальные ключи не меняются.
`--remove [<имя хука>]` убирает только хуки, в команде которых есть имя: `--remove claude-code-hook` (uninstall.sh
server) — хуки сервера; без имени — хуки прежнего плеера `tts-player-hook` (уборка: install.sh client и uninstall.sh
client). Запись, оставшаяся пустой, и событие без записей убираются целиком. Перед записью — копия
`settings.json.bak-<дата время>`, запись атомарная, права файла сохраняются. В stdout — что сделано, с именем хука:
«хуки claude-code-hook вписаны в …», «хуков tts-player-hook в … нет». Путь хука не абсолютный — usage, выход 2;
`settings.json` не JSON или не объект — файл не меняется, выход 1.
