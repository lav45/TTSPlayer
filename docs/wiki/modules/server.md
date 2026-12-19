---
type: Module
title: "Сервер: хранилище и журнал событий"
description: "tts_server.store.Store: сессии и сообщения в sqlite, журнал событий, эпоха."
sources:
  - resource: ../../../server/tts_server/store.py
  - resource: ../../../server/tests/test_store.py
verified: 2026-12-19T00:29:31Z
---

# Сервер: хранилище и журнал событий

Сервер — пакет `tts_server` в `server/` (Python 3.15, только стандартная библиотека). Плеер (`tts_player/`) от него не
зависит. Сейчас в пакете одно хранилище; маршруты приёма ходят в него через `Store`.

## Store

`Store(path)` создаёт файл sqlite и схему, если их нет. Таблицы: `sessions` (id, cwd, harness), `messages`, `events`
(журнал) и `meta` (эпоха). Каждая операция вместе со своими событиями идёт в одной транзакции (`BEGIN IMMEDIATE`),
операции разных потоков — по очереди. Сервер сам ничего не удаляет: сообщения и сессия уходят только с `close_session`.

- `open_session(session_id, cwd, harness)` — `True`, если сессия создана; уже была — `False`, без события.
- `add_message(session_id, kind, text)` — номер сообщения; незнакомая сессия сначала открывается (`cwd` — `None`,
  harness — `unknown`). `kind`: `reply`, `intermediate`, `question`.
- `close_session(session_id)` — убирает сессию и её сообщения; незнакомая — ничего, без события.
- `select_session(session_id)` — `False`, если сессии нет, без события.
- `events_after(n)` — события с номером больше `n` по порядку: `Event(n, type, data, at)`.

## События и номера

Тип события — `{entity}.{action}`: `session.opened`, `session.closed`, `session.selected`, `message.created`. В `data`
всегда `session_id`; `at` — время ISO 8601 с часовым поясом. Номер `n` растёт на 1 с каждым событием, счётчик один на
все типы; номер сообщения (`id` в `message.created`) — `n` его события. Полный номер события для клиента —
`<эпоха>:<n>`.

## Эпоха

`Store.epoch` — случайная строка, которую хранилище записывает при создании файла. Тот же файл при повторном открытии
даёт ту же эпоху, новый файл — другую: клиент по эпохе узнаёт, что журнал, который он помнит, пропал.

## Тесты

`server/tests/test_store.py`, на временных файлах. Запуск в контейнере `python:3.15-slim` из каталога `server`:
`python3 -I -m unittest discover -s tests -t .` (`-t .` нужен: режим `-I` не кладёт каталог пакета в путь импорта).
