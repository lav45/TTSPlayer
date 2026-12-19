---
type: Module
title: "HTTP API плеера и клиент"
description: "Единственный вход плеера: ApiServer, клиент player_api и команда session."
sources:
  - resource: ../../../tts_player/api_server.py
  - resource: ../../../tts_player/player_api.py
  - resource: ../../../tts_player/session_command.py
verified: 2026-12-19T17:43:25Z
---

# HTTP API плеера и клиент

HTTP API — единственный вход плеера: хуки Claude Code, `tts-player session`, `claude-tts speak`, `tts-player sink`
демона, плагин OpenCode и любой сетевой клиент говорят с ним только так. Адреса в [настройках](settings-and-runtime.md)
нет; клиент ходит на `TTS_PLAYER_URL`, иначе на 127.0.0.1:8737. Проверки доступа нет.

## Сервер

`ApiServer` (`api_server.py`) работает в своём потоке (`ThreadingHTTPServer`, есть вариант для IPv6).
`listen(host, port)` запускает сервер или перезапускает на новом адресе; тот же адрес ничего не меняет. Запрос, который
меняет плеер или читает его состояние, выполняется в главном цикле GLib (`run_on_main`); не выполнен за `MAIN_LOOP_WAIT`
— 503. Поэтому ответ приходит, когда плеер уже сделал своё.

Запросы:

- `GET /health` — 200 `{"ok": true}`.
- `GET /sessions` — активная сессия и список `{id, project}`.
- `POST /session` — `{"op": "add"|"remove"|"clear"|"select", "session", "cwd"}`; `cwd` нужен для `add` и `clear`.
- `POST /speak` — задача хука JSON-объектом (`text` обязателен) или просто текст. Без `session_id` сессия `network`; с
  `cwd` (и для `network` всегда) сначала `add`. Голос задачи (`persona`, `speed`) плеер не берёт: озвучивает голосом
  своих настроек. Ответ 202 с id.
- `POST /sentence?task=<id>&name=<имя>` — тело WAV (до `MAX_SENTENCE_BYTES`); файл ложится в `store/`
  ([SentenceStore](synthesis-and-storage.md)) в потоке сервера, предложение уходит в плеер. Ответ 202.

Негодный запрос — 400, неизвестный путь — 404, сбой плеера или записи — 500. Что зовёт сервер у плеера, описывает
`ApiPlayer`; реализует его [Player](player-core.md). `parse_task` собирает `HookTask`: нет строковых id и text — ошибка,
негодные timestamp и speed — значения по умолчанию с предупреждением.

## Клиент

`player_api.py` — клиент на стандартной библиотеке: `health`, `sessions`, `session`, `sentence`. Адрес — `player_url`
(`TTS_PLAYER_URL`, иначе `DEFAULT_URL`). Плеер не отвечает — `PlayerUnavailable`, ответил ошибкой — `PlayerError` с
кодом HTTP.

## Команда session

`session_command.py` — подкоманда `python3 -m tts_player session add|remove|clear|select|has`
([__main__](window-and-view.md) передаёт ей аргументы). Каждая операция — запрос через `player_api`; `has` возвращает 0,
если сессия есть в списке запущенного плеера, иначе 1.
