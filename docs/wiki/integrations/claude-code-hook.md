---
type: Integration
title: "Хук claude-code-hook"
description: "bin/claude-code-hook: JSON хука Claude Code уходит на сервер по К1 фоновым curl с повторами, журнал hook.log"
sources:
  - resource: ../../../bin/claude-code-hook
  - resource: ../../../tests/test_claude_code_hook.py
verified: 2026-12-19T12:08:13Z
---

# Хук claude-code-hook

`bin/claude-code-hook <событие>` отдаёт серверу JSON хука Claude Code как есть (stdin) запросом
`POST <адрес>/claude-code/<событие>` (К1, [приём хуков на сервере](../modules/server/claude-code-hooks.md)). События:
`start`, `end`, `prompt`, `stop`, `pre-tool-use`, `post-tool-use`. Только bash и curl.

## Адрес

`TTS_SERVER_URL` из файла `.env` рядом с настоящим файлом скрипта (симлинк раскрывается `readlink -f`), иначе
`http://127.0.0.1:8737`. Файл разбирается построчно: берётся только ключ `TTS_SERVER_URL`, остальное пропускается,
значения не исполняются. `bin/.env` в `.gitignore`.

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
- вызов без события или с неизвестным — причина; запрос не уходит, код 0.

Тест `tests/test_claude_code_hook.py` поднимает заглушку сервера на `http.server` в процессе теста и копирует скрипт во
временный каталог со своим `.env`; настоящий `bin/.env` и порт 8737 не затрагиваются.
