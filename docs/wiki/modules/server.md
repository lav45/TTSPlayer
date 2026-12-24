---
type: Module
title: "Сервер: хранилище и журнал событий"
description: "tts_server: хранилище Store, маршруты К2, поток событий К3, маршруты К6, окружение и запуск serve."
sources:
  - resource: ../../../server/tts_server/store.py
  - resource: ../../../server/tts_server/api.py
  - resource: ../../../server/tts_server/config.py
  - resource: ../../../server/tts_server/__main__.py
  - resource: ../../../server/tests/test_store.py
  - resource: ../../../server/tests/test_api.py
  - resource: ../../../server/tests/test_events.py
  - resource: ../../../server/tests/test_paging.py
  - resource: ../../../server/tests/test_config.py
  - resource: ../../../server/tests/test_service.py
  - resource: ../../../server/Dockerfile
  - resource: ../../../server/compose.yaml
  - resource: ../../../server/.env.example
  - resource: ../../../server/systemd/tts-server-service
  - resource: ../../../server/systemd/tts-server.service
  - resource: ../../../tts/tts_service/api.py
  - resource: ../../../tts/tts_service/config.py
verified: 2026-12-19T14:13:19Z
---

# Сервер: хранилище и журнал событий

Сервер — пакет `tts_server` в `server/` (Python 3.15, только стандартная библиотека). Плеер (`tts_player/`) от него не
зависит. Маршруты приёма (`api.py`) ходят в хранилище только через `Store`.

## Store

`Store(path)` создаёт файл sqlite и схему, если их нет. Таблицы: `sessions` (id, cwd, harness, отметка закрытия
`closed`, номер `opened_n` и время `opened_at` последнего `session.opened`), `messages` (с индексами по сессии и номеру
и по `julianday(at)` — по нему `purge` ищет просроченные), `events` (журнал) и `meta` (эпоха). Файл, записанный до
отметки закрытия, получает колонку `closed` при открытии (`ALTER TABLE`), его сессии — активные; файл без `opened_n` и
`opened_at` получает их из последнего `session.opened` каждой сессии; в журнале, записанном до К6, `message.created`
хранил текст: при открытии он убирается (`json_remove`), текст отдаётся только по номеру сообщения. Каждая операция
вместе со своими событиями идёт в одной транзакции (`BEGIN IMMEDIATE`), операции разных потоков — по очереди.

`transaction()` — контекст одной транзакции, отдаёт соединение sqlite: операции `Store`, которые поток зовёт внутри
блока, становятся её частью (блокировка повторная, `BEGIN` и `COMMIT` — только у внешнего блока), запросы через
соединение — тоже; всё фиксируется или откатывается вместе. Соединение — только внутри блока. Так своими таблицами в той
же базе пользуются входящая таблица хуков и разбор transcript. Закрытие сессии ничего не удаляет: сообщения и сессия
уходят только по сроку хранения (`purge`).

Сессия активна или закрыта. Закрытая хранится со своими сообщениями, листается (`page`) и читается (`message`), но в
текущее состояние и список активных не входит; `open_session` или новое сообщение открывают её снова.

- `open_session(session_id, cwd, harness)` — `True`, если сессия создана или была закрыта и открыта снова (с новыми
  `cwd` и `harness`), — `session.opened`; уже активна — `False`, без события.
- `add_message(session_id, kind, text)` — номер сообщения; незнакомая сессия сначала открывается (`cwd` — `None`,
  harness — `unknown`), закрытая — открывается снова со своими `cwd` и `harness` (`session.opened`). `kind`: `reply`,
  `intermediate`, `question`. Текст — только в таблице `messages`, в `message.created` его нет.
- `close_session(session_id)` — активная сессия отмечается закрытой, `session.closed`; сообщения и их `message.created`
  остаются; незнакомая или уже закрытая — ничего, без события.
- `select_session(session_id)` — `False`, если активной сессии нет (закрытая тоже), без события.
- `active_sessions()` — активные сессии по времени открытия: `[{session_id, cwd, harness, at}]` — данные последнего
  `session.opened` каждой; берутся из таблицы `sessions`, журнал не читается.
- `page(session_id, iterator, limit)` — страница сообщений сессии `Page`:
  `{data: [{id, kind, title, at}], iterator, prevIterator, done}`, `data` по возрастанию `id`. Без `iterator` — самые
  новые `limit`; `"<id>"` — новее `id`; `"-<id>"` — старее `id`. `iterator` ответа — `id` последнего элемента,
  `prevIterator` — минус `id` первого; пустая `data` — оба `None`; `done` — в сторону запроса (без `iterator` — к
  старым) сообщений больше нет. Нет сессии — `None`; закрытая листается.
- `message(session_id, message_id)` — `{id, session_id, kind, text, at}`; нет такого сообщения в этой сессии (или срок
  хранения истёк) — `None`.
- `on_sessions_removed(forget)` — модуль со своей таблицей по сессиям (`claude_code_ended`, `transcripts`) регистрирует
  `forget(db, session_ids)`: `purge` зовёт его в своей транзакции с номерами удаляемых сессий.
- `purge(now, retention)` — удаляет сообщения старше `retention` на момент `now` вместе с их `message.created`,
  `session.selected` старше `retention` и закрытые сессии, в которых сообщений не осталось (активная без сообщений
  остаётся), вместе с их событиями (`session.opened`, `session.closed`, `session.selected`) и строками, которые убирают
  зарегистрированные `forget`; число удалённых сообщений. Время сравнивается с часовым поясом (`julianday`), а не
  строкой.
- `events_after(n)` — события с номером больше `n` по порядку: `Event(n, type, data, at)`.
- `state()` — `(события, последний номер)`: последний `session.opened` каждой активной сессии по возрастанию `n` (из
  таблицы `sessions`, не из журнала); закрытые сессии, `message.created` и `session.selected` не входят — сообщения
  клиент берёт постранично (`page`). Последний номер — `last_number()` на тот же момент (чтение под одной блокировкой).
- `last_number()` — последний номер журнала (счётчик `last_n` из `meta`, не меньше `MAX(n)`); журнал пуст — 0.
- `wait_after(n, timeout)` — события с номером больше `n`; их нет — ждёт первое новое не дольше `timeout` секунд, не
  дождался — `[]`. Ждущих уведомляют после фиксации транзакции: они читают журнал уже с новым событием.
- `wake()` — будит все `wait_after`, и ждущие, и начатые после: они сразу возвращают, что есть. Действует до закрытия
  хранилища — это остановка сервера.

## События и номера

Тип события — `{entity}.{action}`: `session.opened`, `session.closed`, `session.selected`, `message.created`. В `data`
всегда `session_id`; в `message.created` — `{id, session_id, kind, title, at}`, без текста; `title` — заголовок
(`store.title`: текст одной строкой не длиннее `TITLE_CHARS` = 120 символов, длиннее — обрезан по слову с «…»; журнал
без него получает его при открытии хранилища); `at` — время ISO 8601 с часовым поясом. Номер `n` растёт с каждым
событием, счётчик один на все типы и монотонный: последний номер лежит в `meta` (`last_n`), а не вычисляется как
`MAX(n)`, поэтому удаление событий при `purge` не возвращает их номера, а в ряду номеров бывают пропуски; номер
сообщения (`id` в `message.created`) — `n` его события. Полный номер события для клиента — `<эпоха>:<n>`.

## Эпоха

`Store.epoch` — случайная строка, которую хранилище записывает при создании файла. Тот же файл при повторном открытии
даёт ту же эпоху, новый файл — другую: клиент по эпохе узнаёт, что журнал, который он помнит, пропал.

## Маршруты К2

`api.make_server(store, inbox, host, port)` — `api.EventServer` (`ThreadingHTTPServer`); таблица `ROUTES` и диспетчер в
`api.Handler`. Тела запросов и ответов — JSON, `session_id` в пути — после процентного декодирования. Диспетчер
`Handler` (`dispatch`, `read_body`, `find_route`, `json_object`, `reply`) и чтение окружения (`config.read_text`,
`config.read_number`) скопированы в `tts/tts_service/api.py` и `tts/tts_service/config.py` [TTS
сервиса](tts-service.md): сервер и сервис — отдельные образы, копии правятся вместе, вручную.

| Запрос                                                                                                        | Ответ                                          | Событие            |
|---------------------------------------------------------------------------------------------------------------|------------------------------------------------|--------------------|
| `POST /sessions` `{session_id, cwd, harness}` — все три строки, `session_id` непустой                         | 201 создана или открыта снова, 200 активна     | `session.opened`   |
| `DELETE /sessions/{sid}` — отмечает закрытой, сообщения хранятся                                              | 204, незнакомая или закрытая сессия — тоже     | `session.closed`   |
| `POST /sessions/{sid}/select`                                                                                 | 204, нет активной сессии — 404                 | `session.selected` |
| `POST /sessions/{sid}/messages` `{text, kind}` — `text` непустой, `kind`: `reply`, `intermediate`, `question` | 201 `{"id": n}`; незнакомая сессия открывается | `message.created`  |

Ошибки: 400 — битый JSON, не объект, поле не того вида; 413 — `Content-Length` больше 1 МБ (`MAX_BODY`), тело не
читается и хранилище не меняется; 404 — неизвестный путь; 405 — неизвестный метод пути, с заголовком `Allow`; 500 — сбой
при обработке. У каждой ошибки тело `{"error": "<причина>"}`. Журнал запросов не ведётся, ошибки идут в stderr.

## Маршруты К6

Только чтение; `session_id` в пути — после процентного декодирования.
`make_server(store, inbox, host, port, page_limit)` получает размер страницы без `limit` (`Config.page_limit`).

| Запрос                                          | Ответ                                                                                                             |
|-------------------------------------------------|-------------------------------------------------------------------------------------------------------------------|
| `GET /sessions`                                 | 200 `[{session_id, cwd, harness, at}]` — только активные (`Store.active_sessions`)                                |
| `GET /sessions/{sid}/messages?limit=&iterator=` | 200 `Store.page`: `{data, iterator, prevIterator, done}`, `data` без `text`; нет сессии — 404; закрытая листается |
| `GET /sessions/{sid}/messages/{id}`             | 200 `{id, session_id, kind, text, at}`; нет в этой сессии, срок хранения истёк или `id` не число — 404            |

`limit` — целое 1…250 (`MAX_PAGE_LIMIT`), без него — `page_limit` сервера; `iterator` — `<id>` или `-<id>`. Оба — только
цифры ASCII (`ascii_number`: без пробелов, знака, `1_0`, арабских цифр), значение не больше наибольшего целого sqlite
(`MAX_INTEGER`), параметр один раз; иначе 400 `{"error": "limit: …"}` или `{"error": "iterator: …"}`, до обращения к
хранилищу (неверный запрос к неизвестной сессии — тоже 400). Тот же разбор у номера в `Last-Event-ID` К3. Остальные
методы этих путей — 405 с `Allow`.

## Хуки Claude Code К1

`POST /claude-code/{event}`, входящая таблица, разборщик и разбор transcript — [приём хуков Claude Code
К1](server/claude-code-hooks.md).

## Поток событий К3

`GET /events` держит соединение и пишет журнал событий в формате SSE: `200`,
`Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache`, `Connection: close`, без `Content-Length`;
соединение закрывается вместе с потоком. Первая строка — `retry: 3000`. Событие журнала — три строки и пустая:

```
id: <эпоха>:<n>
event: message.created
data: {"id": 43, "session_id": "…", "kind": "reply", "at": "…"}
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

| Переменная                  | По умолчанию | Значение                                                          |
|-----------------------------|--------------|-------------------------------------------------------------------|
| `TTS_SERVER_HOST`           | `0.0.0.0`    | непустая строка                                                   |
| `TTS_SERVER_PORT`           | `8737`       | целое 1–65535                                                     |
| `TTS_SERVER_DATA`           | `/data`      | каталог данных, создаётся; в нём файл `server.db`                 |
| `TTS_SERVER_RETENTION_DAYS` | `30`         | срок хранения сообщений, дней: целое от 1 до `timedelta.max.days` |
| `TTS_SERVER_PAGE_LIMIT`     | `10`         | размер страницы сообщений К6 без `limit` в запросе: целое 1–250   |

Хранилище чистится по сроку (`Store.purge`) при старте, до первой строки вывода, и потом раз в `PURGE_INTERVAL` (3600 с)
в потоке `RetentionPurge`; сбой чистки, и при старте, и в срок, — строка `purge: …` в stderr, сервер работает, следующая
чистка — в срок. Интервал и окружение задаёт `serve_with(environ, purge_interval)`, `serve` зовёт его с `os.environ` и
`PURGE_INTERVAL`. Первая строка вывода — `http://<host>:<port>/`. Разборщик хуков запускается вместе с сервером. Выход:
0 — SIGTERM или SIGINT (открытые потоки событий кончаются, затем останавливаются чистка по сроку и разборщик —
неразобранные записи остаются в `inbox` — и закрывается хранилище); 1 — адрес не занять (причина в stderr, первая строка
начинается с `<host>:<port>`); 2 — неверное окружение или аргументы (первая строка stderr начинается с имени
переменной). Пакет должен быть в пути импорта: режим `-I` каталог запуска туда не кладёт.

## Тесты

`server/tests/`: `test_store.py` — на временных файлах; `test_api.py` — маршруты на сервере в процессе теста (свободный
порт, временное хранилище); `test_paging.py` — маршруты К6 на таком же сервере; `test_events.py` — `GET /events` на
таком же сервере, поток читается `http.client`, `ping_interval` сервера тест уменьшает; тесты приёма хуков — [приём
хуков Claude Code К1](server/claude-code-hooks.md#тесты); `test_config.py` — окружение, `RetentionPurge` с коротким
интервалом и процесс `serve` (вывод, коды выхода, чистка по сроку при старте и по интервалу, сбой чистки при старте,
`TTS_SERVER_PAGE_LIMIT`, SIGTERM, в том числе при открытом потоке событий; `serve_with` с заглушками запускается через
`python -c`); `test_service.py` — usage и выход 2 `tts-server-service`, `build` с заглушкой `docker`. Запуск в
контейнере `python:3.15-slim` из каталога `server`: `python3 -I -m unittest discover -s tests -t .` (`-t .` нужен: режим
`-I` не кладёт каталог пакета в путь импорта). В образе то же делает стадия `test`:
`docker build --target test -t tts-server:test server && docker run --rm tts-server:test`.

## Образ и установка

`server/Dockerfile`: стадия `app` (`python:3.15-slim`, пакет в `/app/tts_server`; `/app` в пути импорта — файлом
`app.pth` в `site-packages`, потому что `-I` не берёт ни cwd, ни `PYTHONPATH`, а `.pth` читает) и стадия `test` (плюс
тесты и `systemd/`). `server/compose.yaml` поднимает образ `${TTS_SERVER_IMAGE:-tts-server:app}` (другое имя — у теста
стыка, чтобы не задеть образ установки): внутри контейнера `0.0.0.0:8737`, на хосте порт
`${TTS_SERVER_HOST:-127.0.0.1}:${TTS_SERVER_PORT:-8737}` из `server/.env`; `TTS_SERVER_RETENTION_DAYS` и
`TTS_SERVER_PAGE_LIMIT` из `server/.env` уходят в контейнер как есть, без них — значения по умолчанию сервера; данные —
том `${XDG_DATA_HOME:-$HOME/.local/share}/tts/server` → `/data` (там `server.db`); transcript Claude Code — том
`${CLAUDE_PROJECTS_DIR:-$HOME/.claude/projects}` по тому же абсолютному пути внутри контейнера, только на чтение (пути
`transcript_path` из хуков совпадают с путями в контейнере; другой каталог — `CLAUDE_PROJECTS_DIR` в `server/.env`);
`/etc/localtime` только на чтение.

Установка — `./install.sh server` ([роль server](../install/install-script.md#роль-server)); вручную, из каталога
`server`:

```bash
cp .env.example .env   # адрес и порт на хосте, срок хранения, размер страницы; .env в git не идёт
ln -s "$PWD/systemd/tts-server-service" ~/.local/bin/tts-server-service
systemctl --user link "$PWD/systemd/tts-server.service"
systemctl --user enable --now tts-server.service
```

`tts-server-service start` собирает образ, если его нет, и держит `docker compose up` на переднем плане; `stop` —
`docker compose down`; `build` — `docker compose build` (образ из текущего кода: `install.sh server` зовёт его перед
перезапуском сервиса); без аргумента или с другим — usage в stderr и выход 2. Новый код в уже установленный сервис —
`tts-server-service build` и `systemctl --user restart tts-server.service` (или повторный `./install.sh server`).
