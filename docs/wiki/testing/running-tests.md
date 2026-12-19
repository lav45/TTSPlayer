---
type: Testing
title: "Запуск тестов и общие заглушки"
description: "Команда запуска, окружение GIO без GVfs, общие заглушки API плеера и MPRIS"
sources:
  - resource: ../../../tests/__init__.py
  - resource: ../../../tests/test_tests_env.py
  - resource: ../../../tests/fake_player_api.py
  - resource: ../../../tests/mpris_fake.py
  - resource: ../../../tests/server_joint.py
  - resource: ../../../tests/test_sse_joint.py
  - resource: ../../../tests/test_hook_joint.py
verified: 2026-12-19T12:42:15Z
---

# Запуск тестов и общие заглушки

Тесты — `unittest`, лежат в `tests/`. Запуск всех:

```bash
python3 -m unittest discover -s tests
```

Отдельный модуль — `python3 -m unittest tests.<модуль>`.

## Окружение

`tests/__init__.py` ставит `GIO_USE_VFS=local`: GIO работает без GVfs и не касается сессионной шины пользователя. Каждый
модуль тестов первой строкой импортирует `tests` (`import tests  # noqa: F401 — окружение тестов (tests/__init__.py)`),
поэтому переменная стоит при любом способе запуска. Процессы плеера в e2e наследуют её.

`tests/test_tests_env.py` проверяет, что переменная выставлена и что эта строка — первый импорт каждого
`tests/test_*.py` и `tests/gui_window_cases.py`.

## Общие заглушки

- `fake_player_api.py` — `FakePlayerApi`: настоящий `ApiServer` над настоящим списком сессий (`Sessions` во временном
  файле) и `SentenceStore` во временном каталоге. Задачи, предложения и вызовы плеера (`add`, `remove`, `clear`,
  `select`) запоминаются; вызовы идут прямо в потоке сервера, без цикла GLib. `start()` слушает порт, `stop()`
  останавливает, `free_port()` даёт порт, который никто не слушает (для «плеер не запущен»). Используют тесты клиентов
  API: `test_daemon_interception`, `test_player_hook`, `test_session_command`, `test_sink_command`, `test_player_e2e`
  (только `free_port`).
- `mpris_fake.py` — `FakeBus` (своя шина `Gio.TestDBus` на каждый тест; `address` — для `DBUS_SESSION_BUS_ADDRESS`
  процесса плеера) и `FakePlayer` (MPRIS-плеер `org.mpris.MediaPlayer2.<имя>`: отвечает на `Get(PlaybackStatus)`,
  `Pause`, `Play`, шлёт `PropertiesChanged`, пишет вызовы в `calls`). Режимы: `ANSWER`, `ERROR` (ошибка D-Bus), `SILENT`
  (на `Pause` не отвечает до `answer_pending()`). `vanish()` убирает имя с шины. Используют `test_media_keys`,
  `test_mpris_pause`, `test_player`, `test_player_e2e`.

## Стык с сервером

Общее обоих тестов стыка — `tests/server_joint.py`: адрес `TTS_SERVER_URL`, сторожевой таймер `WATCHDOG` (15 с: ответ
сервера и событие потока), причина пропуска без адреса, `wait_for_server()` (ждать первого ответа поднятого контейнера)
и `delete_session(session_id)` (уборка сессии, сбой уборки не заслоняет сбой теста).

`tests/test_sse_joint.py` — `EventStream` на хосте против настоящего сервера в compose: сессия и сообщение по К2
(`urllib.request`) приходят по К3 как `session.opened` и `message.created`; второй поток с курсором первого получает
только позднее; курсор после текущего состояния (блок с одним id) не возвращает `session.selected`, сделанный до
подключения; курсор чужой эпохи даёт `stream.reset`, затем состояние. Перед случаями тест ждёт, пока сервер начнёт
отвечать (до 15 с). Идентификаторы сессий уникальны на запуск, тест удаляет свои сессии (`DELETE /sessions/{sid}`; сбой
уборки не заслоняет сбой теста). Без `TTS_SERVER_URL` все случаи пропускаются (`skipped`), поэтому `discover` его не
требует.

Запуск — отдельно от установленного сервера: свой проект compose (`tts-server-joint`), свой образ (`tts-server:joint`),
порт 18737 вместо 8737 и данные во временном каталоге (`XDG_DATA_HOME`); после теста контейнер, сеть, образ и каталог
убираются, код выхода — теста:

```bash
(export COMPOSE_PROJECT_NAME=tts-server-joint TTS_SERVER_IMAGE=tts-server:joint TTS_SERVER_PORT=18737 \
   XDG_DATA_HOME="$(mktemp -d)"
 (cd server && docker compose up -d --build) \
   && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_sse_joint
 status=$?
 (cd server && docker compose down --rmi all)
 rm -rf "$XDG_DATA_HOME"
 exit $status)
```

### Стык хука

`tests/test_hook_joint.py` — скрипт [`bin/claude-code-hook`](../integrations/claude-code-hook.md) на хосте → сервер в
compose → `EventStream` на хосте. Скрипт запускается копией во временном каталоге с собственным `.env`
(`TTS_SERVER_URL`), журнал `hook.log` — туда же (`XDG_STATE_HOME`): живой `bin/.env` не нужен. Transcript лежит в
`CLAUDE_PROJECTS_DIR` (временный каталог, compose монтирует его в контейнер по тому же пути `:ro`) и собирается из
образцов `server/tests/fixtures/*.jsonl`. Один ход одной сессии: `start` → `session.opened` (`claude-code`, тот же
`cwd`); `prompt` с введённым текстом (признак — запись запроса в transcript через монтирование) → `session.selected`;
`post-tool-use` после дописанного текста → `intermediate`; `pre-tool-use` AskUserQuestion → `question`; `stop` →
`reply`; `end` → `session.closed`. Хук шлёт в фоне, поэтому тест ждёт событий потока (`Collector`, до 15 с), а не спит,
и зовёт следующий хук после события предыдущего. Без `TTS_SERVER_URL` тест пропускается; без `CLAUDE_PROJECTS_DIR`
падает. Сессию тест удаляет.

Запуск — как у стыка выше, но с `CLAUDE_PROJECTS_DIR` и модулем `tests.test_hook_joint`:

```bash
(export COMPOSE_PROJECT_NAME=tts-server-joint TTS_SERVER_IMAGE=tts-server:joint TTS_SERVER_PORT=18737 \
   XDG_DATA_HOME="$(mktemp -d)" CLAUDE_PROJECTS_DIR="$(mktemp -d)"
 (cd server && docker compose up -d --build) \
   && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_hook_joint
 status=$?
 (cd server && docker compose down --rmi all)
 rm -rf "$XDG_DATA_HOME" "$CLAUDE_PROJECTS_DIR"
 exit $status)
```

Тесты окна и e2e плеера — на странице [GUI-тесты окна и e2e](gui-and-e2e.md).
