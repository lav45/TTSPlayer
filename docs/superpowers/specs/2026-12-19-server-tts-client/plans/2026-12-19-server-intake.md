# Сервер: общий приём (К2) — план реализации

**Status:** accepted

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers-extended-cc:subagent-driven-development (recommended) or superpowers-extended-cc:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** сервер в Docker-контейнере принимает сессии и сообщения по К2, хранит их в sqlite и ведёт журнал событий;
плагин OpenCode шлёт в него вместо API плеера.

**Architecture:** новый каталог `server/` — пакет `tts_server` на Python 3.15, только стандартная библиотека: хранилище
(`sqlite3`, журнал событий с эпохой), HTTP-приём (`http.server.ThreadingHTTPServer`), запуск
`python3 -I -m tts_server serve`. Образ и тесты — по образцу `~/Programs/notify`: `Dockerfile` со стадиями `app` и
`test`, `compose.yaml`, `.env`, пользовательский сервис systemd. Плагин OpenCode переходит с `/speak` и `/session`
плеера на маршруты К2.

**Tech Stack:** Python 3.15 (`python:3.15-slim`), `sqlite3`, `http.server`, `json` — стандартная библиотека; Docker
Compose; TypeScript плагина OpenCode (без новых зависимостей).

**Test layers:** server-unit — хранилище и маршруты К2 в процессе, `unittest` —
`docker build --target test -t tts-server:test server && docker run --rm tts-server:test`; server-smoke — собранный
образ под compose отвечает по К2 —
`cd server && docker compose up -d --build && curl -fsS -X POST -H 'Content-Type: application/json' -d '{"session_id":"smoke","cwd":"/tmp","harness":"smoke"}' http://127.0.0.1:${TTS_SERVER_PORT:-8737}/sessions; docker compose down`;
плагин OpenCode — автоматических тестов нет, проверка вручную: OpenCode (`opencode run` или TUI) с `TTS_SERVER_URL`
против сервера ветки, события в журнале сервера, `git grep` по старым путям.

**Slice:** К2. Общий приём сервера — у него нет зависимостей, он закладывает хранилище, журнал событий и HTTP-сервер, на
которых стоят К1 (хук Claude Code — те же операции после разбора), К3 и К4.

**Next slices (not planned here), in build order:**
1. К3. Сервер → клиент: поток событий SSE — читает журнал событий, который заводит этот срез; без него клиенту нечего
   показывать.
2. К4. Клиент → сервер: удаление — его результат виден только через события К3.
3. К1. Хук Claude Code → сервер — переводит события хука в операции хранилища этого среза; разбор transcript переносится
   из форка; переключение хуков в `install.sh server`.
4. К5. Клиент → TTS сервис: синтез — независим от сервера; клиент начинает озвучивать, когда уже получает сообщения по
   К3; `install.sh client`.

**Spec:** docs/superpowers/specs/2026-12-19-server-tts-client/design.md

**Assumptions:**
- образ `python:3.15-slim` есть локально (`docker image ls`: `b70a7fb3e60c`) и уже используется `notify` — не
  рискованно;
- `sqlite3` входит в стандартную библиотеку образа — не рискованно (`python:3.*-slim` собран с `_sqlite3`); проверяется
  первым тестом Task 1;
- Docker Compose v5.8.1 установлен (`docker compose version`) — не рискованно;
- плагин OpenCode исполняется внутри `opencode` (`~/.opencode/bin/opencode`), отдельного Node или Bun на машине нет —
  проверка плагина в этом срезе по журналу `plugin.log` и запросам к серверу; решено проверять вручную;
- работа идёт в ветке (worktree), `master` — живая установка, не меняется до слияния (решение карты); сервер ветки
  слушает порт из `.env`, чтобы не столкнуться с плеером на 8737 — для проверки в ветке `.env` ставит другой порт.

## Global Constraints

- Python 3.15, синтаксис 3.15; только стандартная библиотека; запуск `python3 -I`.
- Имена событий — `{entity}.{action}`: `session.opened`, `session.closed`, `session.selected`, `message.created`; поле
  сессии везде — `session_id`.
- Номер события — `<эпоха>:<n>`; эпоха — случайный идентификатор, создаётся вместе с хранилищем; номер сообщения — `n`
  его события `message.created`; счётчик событий один.
- Сервер сам ничего не удаляет: сообщения уходят только по `DELETE /sessions/{sid}` (сессия вместе с сообщениями).
- API без пароля и токена; адрес и порт — из окружения (`.env` для compose).
- Данные — на хосте, `${XDG_DATA_HOME:-~/.local/share}/tts/server`, подключены к контейнеру как `/data`.
- Порт по умолчанию — 8737.

**User decisions (already made):**
- Сервер — Docker-образ на машине агентов; сам ничего не удаляет (карта).
- Python 3.15 в контейнерах, образец устройства — `~/Programs/notify` (карта).
- События `{entity}.{action}`, поле `session_id` везде (карта).
- Закрытая сессия удаляется сразу вместе с сообщениями (карта).
- Работа в ветке; `master` не меняется до слияния (карта).
- Плагин OpenCode проверяется вручную в OpenCode против сервера ветки, без набора тестов на Bun — плагин тонкий, новых
  зависимостей не нужно (2026-12-19).
- Хранилище — `sqlite3` вместо файла JSON-строк; HTTP — `http.server` вместо FastAPI/aiohttp (карта, Decided by me).

---

### Task 1: Хранилище сервера и журнал событий

**Goal:** `tts_server.store.Store` хранит сессии и сообщения в sqlite и пишет событие на каждое изменение.

**Files:**
- Create: `server/tts_server/__init__.py`, `server/tts_server/store.py`, `server/tests/__init__.py`,
  `docs/wiki/modules/server.md`
- Test: `server/tests/test_store.py` — server-unit —
  `docker build --target test -t tts-server:test server && docker run --rm tts-server:test` (до Task 3 —
  `cd server && python3.15 -I -m unittest discover -s tests -t .` в контейнере `python:3.15-slim`:
  `docker run --rm -v "$PWD/server:/app" -w /app python:3.15-slim python3 -I -m unittest discover -s tests -t .`)

**Wiki:** docs/wiki/modules/server.md (новая страница: сервер, хранилище, события)

**Contract:** внутренний интерфейс хранилища, его зовут маршруты К2 (Task 2), позже К1, К3, К4

```
class Store:
    def __init__(self, path: Path) -> None            # создаёт файл и схему; эпоха — при создании
    epoch: str                                         # случайная, неизменна для файла
    def open_session(self, session_id: str, cwd: str | None, harness: str) -> bool   # True — создана, False — уже была
    def close_session(self, session_id: str) -> None   # сессия и её сообщения убраны; нет такой — ничего
    def select_session(self, session_id: str) -> bool  # False — нет сессии
    def add_message(self, session_id: str, kind: Kind, text: str) -> int  # номер сообщения; незнакомая сессия открывается (cwd None)
    Kind = Literal["reply", "intermediate", "question"]

событие в журнале:  (n: int, type: str, data: dict, at: str ISO 8601 с часовым поясом)
  session.opened    {"session_id", "cwd", "harness", "at"}
  session.closed    {"session_id"}
  session.selected  {"session_id"}
  message.created   {"id", "session_id", "kind", "text", "at"}
```

**Acceptance Criteria:**
- [ ] `open_session` новой сессии пишет одно `session.opened` и возвращает True; повтор — False и без события
- [ ] `add_message` возвращает `n` своего события `message.created`; номера растут на 1 с каждым событием
- [ ] `add_message` для незнакомой сессии пишет `session.opened` с `cwd` None, затем `message.created`
- [ ] `close_session` пишет `session.closed`, после него у сессии нет сообщений; закрытие незнакомой — без события
- [ ] `select_session` известной пишет `session.selected`; незнакомой — False без события
- [ ] эпоха сохраняется между открытиями одного файла и разная у двух новых файлов
- [ ] данные переживают закрытие и повторное открытие `Store` на том же файле

**Verify:**
`docker run --rm -v "$PWD/server:/app" -w /app python:3.15-slim python3 -I -m unittest discover -s tests -t .` → `OK`

**Steps:**

- [ ] **Step 1: Падающие тесты** — по каждому критерию отдельный тест на временном файле; падают, потому что `Store`
  нет.
- [ ] **Step 2: Store** — схема: сессии, сообщения, журнал событий, метаданные (эпоха); каждое изменение и его событие —
  в одной транзакции.
- [ ] **Step 3: Страница вики** — `docs/wiki/modules/server.md`: хранилище, события, эпоха; `sources` —
  `server/tts_server/store.py`; `docs/tools/wiki.py index`.
- [ ] **Step 4: Verify** — команда выше, вывод — в отчёт задачи.
- [ ] **Step 5: Commit** — файлы задачи по путям, `docs/wiki/index.md`.

### Task 2: Маршруты К2 и запуск сервера

**Goal:** `python3 -I -m tts_server serve` слушает адрес из окружения и отвечает по К2.

**Files:**
- Create: `server/tts_server/api.py`, `server/tts_server/config.py`, `server/tts_server/__main__.py`
- Modify: `docs/wiki/modules/server.md`
- Test: `server/tests/test_api.py`, `server/tests/test_config.py` — server-unit — команда Task 1

**Wiki:** docs/wiki/modules/server.md

**Contract:** К2. Общий приём сервера (карта)

```http
POST   /sessions                 {"session_id": "…", "cwd": "…", "harness": "opencode"}
       → 201 создана | 200 уже была                                   # → session.opened
DELETE /sessions/{sid}           → 204 (нет такой — тоже 204)         # → session.closed; сообщения сессии убраны
POST   /sessions/{sid}/select    → 204 | 404 нет сессии               # → session.selected
POST   /sessions/{sid}/messages  {"text": "…", "kind": "reply|intermediate|question"}
       → 201 {"id": 42}                                               # → message.created; незнакомая сессия открывается
       → 400 пустой text, неизвестный kind, битый JSON
       → 413 тело больше 1 МБ
ошибки 4xx — тело {"error": "<причина>"}; неизвестный путь — 404, неизвестный метод — 405

окружение serve:  TTS_SERVER_HOST (по умолчанию 0.0.0.0)  TTS_SERVER_PORT (8737, целое 1–65535)  TTS_SERVER_DATA (/data)
первая строка вывода serve:  http://<host>:<port>/
неверное значение окружения — выход 2, первая строка stderr начинается с имени переменной
```

**Acceptance Criteria:**
- [ ] каждая строка К2 выше — отдельный тест на запущенном в процессе сервере (свободный порт, временный каталог
  данных): код ответа и событие в хранилище
- [ ] `POST /sessions` без `session_id` или с пустым — 400; `cwd` и `harness` не строки — 400
- [ ] тело больше 1 МБ — 413, хранилище не меняется
- [ ] `TTS_SERVER_PORT=0`, `70000`, `abc` — выход 2, первая строка stderr `TTS_SERVER_PORT…`
- [ ] `serve` печатает первой строкой адрес и завершается по SIGTERM с кодом 0

**Verify:** команда Task 1 → `OK`

**Steps:**

- [ ] **Step 1: Падающие тесты** — маршруты по контракту выше, проверка окружения, вывод и SIGTERM у `serve`.
- [ ] **Step 2: config** — чтение и проверка окружения, по образцу `load_config` в `~/Programs/notify/notify.py`.
- [ ] **Step 3: api** — таблица маршрутов и диспетчер (404, 405), ограничение тела до чтения, JSON-ответы; операции —
  только через `Store` из Task 1.
- [ ] **Step 4: serve** — `__main__`: окружение → `Store` в каталоге данных → сервер; SIGTERM — штатный выход.
- [ ] **Step 5: Вики** — `docs/wiki/modules/server.md`: маршруты К2, окружение, запуск; `sources` + новые файлы;
  `verified`.
- [ ] **Step 6: Verify** — команда выше, вывод — в отчёт.
- [ ] **Step 7: Commit** — файлы задачи по путям.

### Task 3: Образ, compose и сервис systemd

**Goal:** сервер собирается в образ, тесты идут в стадии `test`, `docker compose up` поднимает его с данными на хосте,
сервис systemd запускает и останавливает.

**Files:**
- Create: `server/Dockerfile`, `server/.dockerignore`, `server/compose.yaml`, `server/.env.example`,
  `server/systemd/tts-server.service`, `server/systemd/tts-server-service`
- Modify: `.gitignore` (`server/.env`), `docs/wiki/modules/server.md`
- Test: server-unit и server-smoke — команды в **Test layers**

**Wiki:** docs/wiki/modules/server.md

**Contract:** запуск сервера на хосте

```
server/.env.example:
  TTS_SERVER_HOST=127.0.0.1      # адрес на хосте
  TTS_SERVER_PORT=8737           # порт на хосте
compose:  образ tts-server:app, порт ${TTS_SERVER_HOST}:${TTS_SERVER_PORT} → 8737 контейнера,
          том ${XDG_DATA_HOME:-${HOME}/.local/share}/tts/server → /data, /etc/localtime:ro
Dockerfile:  FROM python:3.15-slim AS app … CMD ["python3", "-I", "-m", "tts_server", "serve"]
             FROM app AS test … CMD ["python3", "-I", "-m", "unittest", "discover", "-s", "/app/tests", "-t", "/app"]
tts-server-service start|stop   # образа нет — собрать; docker compose up --no-build | docker compose down
systemd/tts-server.service      # ExecStart=%h/.local/bin/tts-server-service start, Restart=on-failure
```

**Acceptance Criteria:**
- [ ] `docker build --target test -t tts-server:test server && docker run --rm tts-server:test` — все тесты Task 1–2
  проходят
- [ ] server-smoke из **Test layers** — `201` на `POST /sessions`, после `down` и нового `up` повтор того же запроса —
  `200` (данные пережили перезапуск контейнера)
- [ ] `tts-server-service` без аргумента — выход 2 и строка usage в stderr

**Verify:** обе команды из **Test layers** (server-unit, server-smoke) → `OK`, затем `201`

**Steps:**

- [ ] **Step 1: Dockerfile и .dockerignore** — стадии `app` и `test` по образцу `~/Programs/notify/Dockerfile`; `/app`
  попадает в путь импорта через файл `.pth` в `site-packages` образа (режим `-I` не берёт ни cwd, ни `PYTHONPATH`, а
  `.pth` из `site-packages` читает), чтобы `python3 -I -m tts_server serve` находил пакет.
- [ ] **Step 2: compose и .env.example** — по контракту выше; `.env` — в `.gitignore`.
- [ ] **Step 3: systemd** — unit и скрипт по образцу `~/Programs/notify/systemd/`.
- [ ] **Step 4: Вики** — `docs/wiki/modules/server.md`: установка вручную (`cp .env.example .env`, ссылка на скрипт,
  `systemctl --user link/enable`), где данные; `sources` + новые файлы.
- [ ] **Step 5: Verify** — обе команды; для smoke в ветке — `.env` с портом, свободным от плеера на 8737.
- [ ] **Step 6: Commit** — файлы задачи по путям.

### Task 4: Плагин OpenCode шлёт в сервер по К2

**Goal:** плагин OpenCode открывает, выбирает и закрывает сессии и отправляет речь ответов на сервер по К2 вместо
`/speak` и `/session` плеера.

**Files:**
- Modify: `integrations/opencode/tts-player/player.ts`, `integrations/opencode/tts-player/index.ts`,
  `integrations/opencode/tts-player/tui.ts`, `integrations/opencode/tts-player/README.md`,
  `docs/wiki/integrations/opencode-plugin.md`
- Test: вручную — OpenCode с `TTS_SERVER_URL` против сервера ветки (решение пользователя: без набора тестов на Bun)

**Wiki:** docs/wiki/integrations/opencode-plugin.md

**Contract:** К2 со стороны плагина

```
адрес сервера:  TTS_SERVER_URL, иначе http://127.0.0.1:8737   (settings.json плеера больше не читается)
session add      → POST   /sessions                {"session_id", "cwd", "harness": "opencode"}
session select   → POST   /sessions/{sid}/select
session remove   → DELETE /sessions/{sid}
речь ответа      → POST   /sessions/{sid}/messages {"text", "kind": "reply"}
таймаут запроса 5 с; сбой — строка в plugin.log, плагин работает дальше
```

**Acceptance Criteria:**
- [ ] в коде плагина нет путей `/speak` и `/session` (`git grep -nE '"/(speak|session)"' integrations/opencode` — пусто)
- [ ] в коде плагина нет чтения `settings.json` плеера и `listen_host`/`listen_port`
  (`git grep -n 'listen_' integrations/opencode` — пусто)
- [ ] OpenCode с плагином против сервера ветки (`TTS_SERVER_URL`): новая вкладка — в журнале сервера `session.opened` с
  `harness` `opencode`; ответ агента — `message.created` kind `reply`; закрытие вкладки — `session.closed`; в
  `plugin.log` строки запросов без ошибок

**Verify:** обе команды `git grep` из критериев → пусто; ручная проверка в OpenCode — по третьему критерию, вывод
журнала сервера в отчёт

**Steps:**

- [ ] **Step 1: Адрес** — `player.ts`: `TTS_SERVER_URL` или значение по умолчанию; чтение настроек плеера убрать.
- [ ] **Step 2: Запросы** — add, select, remove и речь — по контракту выше; поведение при сбое — как сейчас (журнал, без
  исключений наружу).
- [ ] **Step 3: README и вики** — адрес сервера вместо адреса плеера; `docs/wiki/integrations/opencode-plugin.md` с
  новым `verified`.
- [ ] **Step 4: Verify** — команды и ручная проверка.
- [ ] **Step 5: Commit** — файлы задачи по путям.
