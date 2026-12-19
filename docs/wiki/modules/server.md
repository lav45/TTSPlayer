---
type: Module
title: "Сервер: хранилище и журнал событий"
description: "tts_server: хранилище Store, приём хуков Claude Code К1, маршруты К2, поток событий К3, окружение и запуск serve."
sources:
  - resource: ../../../server/tts_server/store.py
  - resource: ../../../server/tts_server/api.py
  - resource: ../../../server/tts_server/inbox.py
  - resource: ../../../server/tts_server/claude_code.py
  - resource: ../../../server/tts_server/config.py
  - resource: ../../../server/tts_server/__main__.py
  - resource: ../../../server/tests/test_store.py
  - resource: ../../../server/tests/test_api.py
  - resource: ../../../server/tests/test_events.py
  - resource: ../../../server/tests/test_inbox.py
  - resource: ../../../server/tests/test_claude_code.py
  - resource: ../../../server/tests/test_config.py
  - resource: ../../../server/tests/test_service.py
  - resource: ../../../server/Dockerfile
  - resource: ../../../server/compose.yaml
  - resource: ../../../server/.env.example
  - resource: ../../../server/systemd/tts-server-service
  - resource: ../../../server/systemd/tts-server.service
verified: 2026-12-19T11:29:10Z
---

# Сервер: хранилище и журнал событий

Сервер — пакет `tts_server` в `server/` (Python 3.15, только стандартная библиотека). Плеер (`tts_player/`) от него не
зависит. Маршруты приёма (`api.py`) ходят в хранилище только через `Store`.

## Store

`Store(path)` создаёт файл sqlite и схему, если их нет. Таблицы: `sessions` (id, cwd, harness), `messages`, `events`
(журнал) и `meta` (эпоха). Каждая операция вместе со своими событиями идёт в одной транзакции (`BEGIN IMMEDIATE`),
операции разных потоков — по очереди. Сервер сам ничего не удаляет: сообщения и сессия уходят только с `close_session`.

- `open_session(session_id, cwd, harness)` — `True`, если сессия создана; уже была — `False`, без события.
- `add_message(session_id, kind, text)` — номер сообщения; незнакомая сессия сначала открывается (`cwd` — `None`,
  harness — `unknown`). `kind`: `reply`, `intermediate`, `question`.
- `close_session(session_id)` — убирает сессию, её сообщения и их события `message.created` из журнала; остальные
  события (в том числе `session.closed`) остаются; незнакомая — ничего, без события.
- `select_session(session_id)` — `False`, если сессии нет, без события.
- `events_after(n)` — события с номером больше `n` по порядку: `Event(n, type, data, at)`.
- `state()` — `(события, последний номер)`: для каждой открытой сессии её `session.opened`, затем `message.created` её
  сообщений, всё по возрастанию `n`; закрытые сессии, их сообщения и `session.selected` не входят. Последний номер —
  `last_number()` на тот же момент (чтение под одной блокировкой).
- `last_number()` — последний номер журнала (счётчик `last_n` из `meta`, не меньше `MAX(n)`); журнал пуст — 0.
- `wait_after(n, timeout)` — события с номером больше `n`; их нет — ждёт первое новое не дольше `timeout` секунд, не
  дождался — `[]`. Ждущих уведомляют после фиксации транзакции: они читают журнал уже с новым событием.
- `wake()` — будит все `wait_after`, и ждущие, и начатые после: они сразу возвращают, что есть. Действует до закрытия
  хранилища — это остановка сервера.

## События и номера

Тип события — `{entity}.{action}`: `session.opened`, `session.closed`, `session.selected`, `message.created`. В `data`
всегда `session_id`; `at` — время ISO 8601 с часовым поясом. Номер `n` растёт с каждым событием, счётчик один на все
типы и монотонный: последний номер лежит в `meta` (`last_n`), а не вычисляется как `MAX(n)`, поэтому удаление событий
при `close_session` не возвращает их номера, а в ряду номеров бывают пропуски; номер сообщения (`id` в
`message.created`) — `n` его события. Полный номер события для клиента — `<эпоха>:<n>`.

## Эпоха

`Store.epoch` — случайная строка, которую хранилище записывает при создании файла. Тот же файл при повторном открытии
даёт ту же эпоху, новый файл — другую: клиент по эпохе узнаёт, что журнал, который он помнит, пропал.

## Маршруты К2

`api.make_server(store, inbox, host, port)` — `api.EventServer` (`ThreadingHTTPServer`); таблица `ROUTES` и диспетчер в
`api.Handler`. Тела запросов и ответов — JSON, `session_id` в пути — после процентного декодирования.

| Запрос                                                                                                        | Ответ                                          | Событие            |
|---------------------------------------------------------------------------------------------------------------|------------------------------------------------|--------------------|
| `POST /sessions` `{session_id, cwd, harness}` — все три строки, `session_id` непустой                         | 201 создана, 200 уже была                      | `session.opened`   |
| `DELETE /sessions/{sid}`                                                                                      | 204, незнакомая сессия — тоже                  | `session.closed`   |
| `POST /sessions/{sid}/select`                                                                                 | 204, нет сессии — 404                          | `session.selected` |
| `POST /sessions/{sid}/messages` `{text, kind}` — `text` непустой, `kind`: `reply`, `intermediate`, `question` | 201 `{"id": n}`; незнакомая сессия открывается | `message.created`  |

Ошибки: 400 — битый JSON, не объект, поле не того вида; 413 — `Content-Length` больше 1 МБ (`MAX_BODY`), тело не
читается и хранилище не меняется; 404 — неизвестный путь; 405 — неизвестный метод пути, с заголовком `Allow`; 500 — сбой
при обработке. У каждой ошибки тело `{"error": "<причина>"}`. Журнал запросов не ведётся, ошибки идут в stderr.

## Хуки Claude Code К1

`POST /claude-code/{event}`, тело — JSON хука Claude Code как есть. `event` — из `claude_code.EVENTS`: `start`, `end`,
`prompt`, `stop`, `post-tool-use`, `pre-tool-use`. Ответ 202 без тела — запись уже во входящей таблице; 400 —
неизвестное событие или тело не JSON-объект, таблица не меняется; 503 — сервер останавливается, запись не принята.
Ошибки — как у К2, `{"error": …}`.

### Входящая таблица и разборщик

`inbox.Inbox(path, handle)` держит таблицу `inbox` в той же базе `server.db` (своё соединение sqlite): `id` — порядок
прихода, `event`, `session_id` из тела (нет строки — пусто), `body`, `at`, `failed`. `accept(event, fields)`
возвращается после записи — маршрут отвечает 202 только после неё, и запись переживает убитый сразу после ответа сервер.

Разборщик (`start()`) отдаёт записи обработчику `handle(event, data, stopping)` по порядку прихода, по одной на сессию:
следующая запись сессии ждёт конца предыдущей, записи других сессий разбираются параллельно, каждая в своём потоке. Итог
записи:

| Обработчик             | Запись                                                                                   |
|------------------------|------------------------------------------------------------------------------------------|
| вернулся               | удаляется                                                                                |
| бросил исключение      | `failed` — причина, строка `inbox: запись … не разобрана: …` в stderr; больше не берётся |
| бросил `inbox.Stopped` | остаётся неразобранной, разбирается после следующего запуска                             |

`stop()`: новые записи не принимаются (`accept` бросает `Stopped`), флаг `stopping` взведён — обработчик, который ждёт,
прерывается `Stopped`; остановка ждёт конца начатых разборов и закрывает соединение. Неразобранные записи остаются в
таблице, запуск продолжает с них.

### Разбор событий

`claude_code.ClaudeCode(store).handle` — обработчик разборщика. Нет `session_id` непустой строкой — `HookError` (запись
помечается упавшей).

| event                           | Операция `Store`                                                                            |
|---------------------------------|---------------------------------------------------------------------------------------------|
| `start`                         | `open_session(session_id, cwd, "claude-code")` → `session.opened`                           |
| `end`                           | `close_session` → `session.closed`                                                          |
| `prompt`                        | `select_session` → `session.selected`, только если `is_typed`                               |
| `stop`                          | `add_message(session_id, "reply", last_assistant_message)`; пустой или из пробелов — ничего |
| `post-tool-use`, `pre-tool-use` | ничего: запись принимается и удаляется без событий                                          |

`is_typed(data, stopping, wait)` — текст ввёл человек, а не Claude Code (уведомление задачи, сообщение другой сессии или
субагента, пробуждение `/loop`, продолжение после лимита). Признаки по порядку: поле `source` (`user` — ввод); запись
запроса в transcript по `transcript_path` (`transcript_prompt_kind`: запись `user` с `promptId` входа или `attachment`
`queued_command` с началом текста; `origin.kind` или `turnOrigin` `human` — ввод), её ждут до `PROMPT_WAIT` (3 с) с
паузой `PROMPT_POLL`; записи нет — служебным считается текст с началом из `SYSTEM_PROMPT_STARTS`. Остановка во время
ожидания — `Stopped`: запрос разбирается после запуска.

## Поток событий К3

`GET /events` держит соединение и пишет журнал событий в формате SSE: `200`,
`Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache`, `Connection: close`, без `Content-Length`;
соединение закрывается вместе с потоком. Первая строка — `retry: 3000`. Событие журнала — три строки и пустая:

```
id: <эпоха>:<n>
event: message.created
data: {"id": 43, "session_id": "…", "kind": "reply", "text": "…", "at": "…"}
```

`data` — `Event.data` одной строкой JSON (`ensure_ascii=False`). С чего поток начинается, решает `Last-Event-ID`:

| Заголовок                                                                              | Начало потока                                                         |
|----------------------------------------------------------------------------------------|-----------------------------------------------------------------------|
| нет                                                                                    | текущее состояние (`Store.state()`) и блок курсора                    |
| `<своя эпоха>:<n>`, `n` — целое ≥ 0 из цифр ASCII, не больше последнего номера журнала | события после `n` (`events_after`), по порядку                        |
| чужая эпоха, другой вид, `n` больше последнего номера                                  | `event: stream.reset`, `data: {}` без `id`, затем то же, что без него |

Блок курсора — одна строка `id: <эпоха>:<последний номер журнала>` и пустая, без `data`: по стандарту SSE событием он не
становится, но курсор клиента встаёт на последний номер. Без него курсор после состояния — номер последнего события
состояния, и после обрыва клиент получил бы события старше, в состояние не вошедшие (`session.selected`). Курсор
проверяется по `Store.last_number()`, текущее состояние читается, только когда курсор не годится.

Дальше поток ждёт новые события (`Store.wait_after`) и пишет их по мере фиксации; за `PING_INTERVAL` (15 с) без событий
пишет строку `: ping`. Курсор у каждого соединения свой: клиенты читают одновременно и друг другу не мешают, маршруты К2
отвечают, пока поток открыт. Клиент закрыл соединение — поток кончается на ближайшей записи (`OSError`), без строки в
stderr. Другой сбой после начала ответа — строка в stderr и конец потока, второго ответа (500) в поток нет.

Потоки запросов `ThreadingHTTPServer` — демоны, `server_close()` их не ждёт. `EventServer.server_close()` ставит флаг
`stopping`, зовёт `Store.wake()`, закрывает сокеты открытых потоков событий (`shutdown`: запись клиенту, который не
читает, обрывается) и ждёт, пока все они выйдут (`EventServer.streaming()`): после остановки сервера ни один поток
событий не трогает хранилище. `GET /events` во время остановки — 503 `{"error": …}`, без обращения к хранилищу.

## Окружение и запуск

`python3 -m tts_server serve` читает (`config.load_config`):

| Переменная        | По умолчанию | Значение                                          |
|-------------------|--------------|---------------------------------------------------|
| `TTS_SERVER_HOST` | `0.0.0.0`    | непустая строка                                   |
| `TTS_SERVER_PORT` | `8737`       | целое 1–65535                                     |
| `TTS_SERVER_DATA` | `/data`      | каталог данных, создаётся; в нём файл `server.db` |

Первая строка вывода — `http://<host>:<port>/`. Разборщик хуков запускается вместе с сервером. Выход: 0 — SIGTERM или
SIGINT (открытые потоки событий кончаются, затем останавливается разборщик — неразобранные записи остаются в `inbox` — и
закрывается хранилище); 1 — адрес не занять (причина в stderr, первая строка начинается с `<host>:<port>`); 2 — неверное
окружение или аргументы (первая строка stderr начинается с имени переменной). Пакет должен быть в пути импорта: режим
`-I` каталог запуска туда не кладёт.

## Тесты

`server/tests/`: `test_store.py` — на временных файлах; `test_api.py` — маршруты на сервере в процессе теста (свободный
порт, временное хранилище); `test_events.py` — `GET /events` на таком же сервере, поток читается `http.client`,
`ping_interval` сервера тест уменьшает; `test_claude_code.py` — `POST /claude-code/{event}` на таком же сервере с
запущенным разборщиком (разбор ждётся по событиям хранилища) и правило `is_typed`, перенесённое из
`tests/test_player_hook.py`; `test_inbox.py` — порядок разбора, упавшие и прерванные записи на `Inbox` с обработчиком
теста и процесс `serve` (запись после SIGKILL и SIGTERM разбирается при следующем запуске); `test_config.py` — окружение
и процесс `serve` (вывод, коды выхода, SIGTERM, в том числе при открытом потоке событий); `test_service.py` — usage и
выход 2 `tts-server-service`. Запуск в контейнере `python:3.15-slim` из каталога `server`:
`python3 -I -m unittest discover -s tests -t .` (`-t .` нужен: режим `-I` не кладёт каталог пакета в путь импорта). В
образе то же делает стадия `test`:
`docker build --target test -t tts-server:test server && docker run --rm tts-server:test`.

## Образ и установка

`server/Dockerfile`: стадия `app` (`python:3.15-slim`, пакет в `/app/tts_server`; `/app` в пути импорта — файлом
`app.pth` в `site-packages`, потому что `-I` не берёт ни cwd, ни `PYTHONPATH`, а `.pth` читает) и стадия `test` (плюс
тесты и `systemd/`). `server/compose.yaml` поднимает образ `${TTS_SERVER_IMAGE:-tts-server:app}` (другое имя — у теста
стыка, чтобы не задеть образ установки): внутри контейнера `0.0.0.0:8737`, на хосте порт
`${TTS_SERVER_HOST:-127.0.0.1}:${TTS_SERVER_PORT:-8737}` из `server/.env`; данные — том
`${XDG_DATA_HOME:-$HOME/.local/share}/tts/server` → `/data` (там `server.db`), `/etc/localtime` только на чтение.

Установка вручную, из каталога `server`:

```bash
cp .env.example .env   # адрес и порт на хосте; .env в git не идёт
ln -s "$PWD/systemd/tts-server-service" ~/.local/bin/tts-server-service
systemctl --user link "$PWD/systemd/tts-server.service"
systemctl --user enable --now tts-server.service
```

`tts-server-service start` собирает образ, если его нет, и держит `docker compose up` на переднем плане; `stop` —
`docker compose down`; без аргумента или с другим — usage в stderr и выход 2.
