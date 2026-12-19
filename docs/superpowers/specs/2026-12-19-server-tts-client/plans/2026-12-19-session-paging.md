# Активные сессии и сообщения постранично (К6) — план реализации

**Status:** accepted

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers-extended-cc:subagent-driven-development (recommended) or superpowers-extended-cc:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** сервер хранит сессии и сообщения по сроку (закрытие не стирает), отдаёт список активных сессий и сообщения
сессии постранично, а текст — по номеру; в потоке событий текста больше нет; у плеера есть модуль, который это читает.

**Architecture:** `Store` получает отметку закрытия сессии вместо удаления, повторное открытие, срок хранения и чистку
по сроку; события `message.created` — только метаданные. Маршруты К6 — в `api.Handler`. Читающая сторона — модуль плеера
`tts_player/server_api.py` на стандартной библиотеке хоста.

**Tech Stack:** Python 3.15 (сервер) и 3.12 хоста (плеер), только стандартная библиотека; Docker Compose. Новых
зависимостей нет.

**Test layers:** server-unit — хранилище, чистка по сроку и маршруты К6 в процессе —
`docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`;
player-unit — модуль `server_api` против заглушки сервера — `python3 -m unittest tests.test_server_api`; joint — модуль
плеера, поток К3 и хук против сервера в compose —
`(export COMPOSE_PROJECT_NAME=tts-server-joint TTS_SERVER_IMAGE=tts-server:joint TTS_SERVER_PORT=18737 XDG_DATA_HOME="$(mktemp -d)" CLAUDE_PROJECTS_DIR="$(mktemp -d)"; (cd server && docker compose up -d --build) && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_sse_joint tests.test_hook_joint tests.test_paging_joint; status=$?; (cd server && docker compose down --rmi all); rm -rf "$XDG_DATA_HOME" "$CLAUDE_PROJECTS_DIR"; exit $status)`.

**Slice:** К6. Клиент → сервер: активные сессии и их сообщения постранично — добавлен в карту после К1; меняет хранение
(срок вместо удаления) и события К3 до того, как их начнёт читать клиент.

**Next slices (not planned here), in build order:**
1. К5. Клиент → TTS сервис: синтез — последний: клиент берёт активные сессии и сообщения по К6, события по К3 и
   озвучивает; каталог голосов, настройки хранения в плеере, `install.sh client`, удаление старого кода плеера.

**Spec:** docs/superpowers/specs/2026-12-19-server-tts-client/design.md

**Assumptions:**
- Постраничный просмотр — по образцу svix (`iterator`, `prevIterator` с минусом, `done`, `limit`): форма ответа записана
  в карте, внешней библиотеки нет — не рискованно.
- Сессия Claude Code после `--resume`/`--continue` приходит с тем же `session_id` — так её видит нынешний хук
  (`open_elsewhere`, реестр `~/.claude/sessions`); сервер в любом случае отдаёт `start` как повторное открытие.
- Тесты, которые ждут `text` в `message.created` или удаления сообщений при закрытии (`server/tests/`,
  `tests/test_sse_joint.py`, `tests/test_hook_joint.py`), меняются вместе с поведением — это решение карты.
- Известный исходный провал `test_long_voice_description_does_not_widen_window` чинится в срезе клиента (карта).

## Global Constraints

- Срок хранения — `TTS_SERVER_RETENTION_DAYS` (по умолчанию 30) от времени сообщения; размер страницы —
  `TTS_SERVER_PAGE_LIMIT` (по умолчанию 10), `limit` в запросе — 1…250.
- `DELETE /sessions/{sid}` отмечает сессию закрытой и шлёт `session.closed`; сообщения остаются до конца срока.
- `message.created` в потоке и элементы списка — только метаданные `{id, session_id, kind, at}` (в списке без
  `session_id`); текст — только `GET /sessions/{sid}/messages/{id}`.
- Текущее состояние без `Last-Event-ID` и `GET /sessions` — только активные (не закрытые) сессии.
- Python 3.15 и только стандартная библиотека в `server/`; модуль плеера — стандартная библиотека Python хоста.
- Docker run/create — с `--label owner=claude-code --name claude-<назначение>`.

**User decisions (already made):**
- Хранение чатов как в Claude Code: срок в настройках сервера, по умолчанию 1 месяц; закрытая сессия возвращается при
  `--resume`/`--continue` (2026-12-19).
- Постранично по образцу svix: `?iterator=<id>` и `?iterator=-<id>`, по умолчанию 10 (2026-12-19).
- Список и события — только метаданные, текст скачивается при прослушивании (2026-12-19).
- Активные сессии, `GET /sessions` — для первого подключения и после очистки кэша плеера (2026-12-19).

---

### Task 1: Хранилище — закрытие без удаления, повторное открытие, срок хранения, события без текста

**Goal:** `Store` отмечает сессию закрытой, открывает её снова, чистит сообщения по сроку и пишет `message.created` без
текста.

**Files:**
- Modify: `server/tts_server/store.py`, `server/tts_server/config.py`, `server/tts_server/__main__.py` (чистка при
  старте и раз в час), `server/tts_server/api.py` (`POST /sessions` — 201 при повторном открытии),
  `server/compose.yaml`, `server/.env.example`
- Test: `server/tests/test_store.py`, `server/tests/test_config.py`, `server/tests/test_api.py`,
  `server/tests/test_events.py`, `server/tests/test_claude_code.py` — server-unit —
  `docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`

**Wiki:** docs/wiki/modules/server.md, docs/wiki/modules/server/claude-code-hooks.md

**Contract:** внутренний интерфейс хранилища, его зовут маршруты К2, К3, К6 и разборщик К1

```python
class Store:
    def open_session(self, session_id: str, cwd: str | None, harness: str) -> bool
        # True — создана или открыта снова (была закрыта): session.opened; False — уже активна, без события
    def close_session(self, session_id: str) -> None
        # активная — отмечается закрытой, session.closed; сообщения остаются; нет или уже закрыта — без события
    def add_message(self, session_id: str, kind: Kind, text: str) -> int
        # message.created {id, session_id, kind, at} — без text; закрытая сессия открывается снова
    def purge(self, now: datetime, retention: timedelta) -> int
        # удаляет сообщения старше retention и их message.created; закрытые сессии без сообщений — тоже; число удалённых сообщений
    def active_sessions(self) -> list[dict]          # [{session_id, cwd, harness, at}] по времени открытия
    def page(self, session_id: str, iterator: str | None, limit: int) -> Page | None   # None — нет сессии
    def message(self, session_id: str, message_id: int) -> dict | None
```

`Page` — `{data: [{id, kind, at}], iterator: str | None, prevIterator: str | None, done: bool}` по правилам К6 (Task 2).

**Acceptance Criteria:**
- [ ] после `close_session` сообщения сессии читаются `message()` и `page()`, в журнале `session.closed`,
  `message.created` сессии остаются
- [ ] `open_session` закрытой сессии → `True` и `session.opened`; `POST /sessions` в этом случае → 201
- [ ] `message.created` в журнале и в потоке К3 — без поля `text`
- [ ] `state()` и `active_sessions()` — без закрытых сессий
- [ ] `purge` удаляет сообщение старше срока вместе с его `message.created`, сообщение моложе — оставляет; закрытая
  сессия без сообщений исчезает из базы; активная без сообщений остаётся
- [ ] `TTS_SERVER_RETENTION_DAYS` и `TTS_SERVER_PAGE_LIMIT`: по умолчанию 30 и 10, неверное значение — выход 2 с именем
  переменной в stderr; `compose.yaml` и `.env.example` их передают
- [ ] `serve` чистит по сроку при старте и раз в час (интервал задаётся тестом)
- [ ] сессия Claude Code: `end` закрывает без удаления, следующий `start` той же сессии открывает снова, история на
  месте

**Verify:**
`docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`
→ `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — по критериям выше; старые тесты, ждущие удаления при закрытии или `text` в событии,
  меняются по карте.
- [ ] **Step 2: Implement** — против интерфейса выше; схема — колонка отметки закрытия у `sessions`, миграция
  существующего файла без потери данных.
- [ ] **Step 3: Wiki** — страницы из **Wiki**; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 2: Маршруты К6

**Goal:** сервер отдаёт активные сессии, сообщения сессии постранично и текст сообщения по номеру.

**Files:**
- Modify: `server/tts_server/api.py`, `server/tts_server/store.py` (`page`, если не закончен в Task 1)
- Test: `server/tests/test_paging.py` — server-unit —
  `docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`

**Wiki:** docs/wiki/modules/server.md

**Contract:** К6

```http
GET /sessions
→ 200 [{"session_id": "…", "cwd": "/home/…/proj", "harness": "claude-code", "at": "…"}, …]
       # только активные (не закрытые) сессии

GET /sessions/{sid}/messages?limit=10&iterator=<id>|-<id>
→ 200 {"data": [{"id": 43, "kind": "reply", "at": "…"}, …],
       "iterator": "57", "prevIterator": "-43", "done": false}
       # без iterator — самые новые limit; iterator=<id> — новее id; iterator=-<id> — старее id;
       # data — по возрастанию id; done — дальше в эту сторону сообщений нет
       # limit — 1…250, без него — TTS_SERVER_PAGE_LIMIT (по умолчанию 10)
→ 400 неверный limit или iterator
→ 404 нет сессии

GET /sessions/{sid}/messages/{id}
→ 200 {"id": 43, "session_id": "…", "kind": "reply", "text": "…", "at": "…"}
→ 404 нет сообщения в этой сессии (или срок хранения истёк)
```

Правила указателей (решение плана по образцу svix): `iterator` ответа — номер последнего элемента `data` (для шага
вперёд), `prevIterator` — минус номер первого (для шага назад); пустая `data` — оба `null`; `done` — в направлении
запроса больше нет; без `iterator` направление — назад (самые новые), `done` — нет более старых.

**Acceptance Criteria:**
- [ ] `GET /sessions` — только активные, у каждой `session_id`, `cwd`, `harness`, `at`
- [ ] 25 сообщений, `limit` по умолчанию 10: без `iterator` — номера 16…25, `done` false; по `prevIterator` — 6…15; ещё
  раз — 1…5 и `done` true; по `iterator` с первой страницы назад — снова 16…25
- [ ] `limit=0`, `limit=251`, `limit=x`, `iterator=abc`, `iterator=--3` → 400 с `{"error"}`
- [ ] нет сессии → 404; закрытая сессия листается (её видно после `--resume`)
- [ ] `GET …/messages/{id}` отдаёт текст; номер из другой сессии или удалённый по сроку → 404
- [ ] элементы списка — без `text`
- [ ] `TTS_SERVER_PAGE_LIMIT=3` меняет размер страницы по умолчанию

**Verify:**
`docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`
→ `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — сервер в процессе теста, по критериям выше.
- [ ] **Step 2: Implement** — маршруты в таблице `ROUTES`, разбор `limit`/`iterator` строгий (только цифры ASCII).
- [ ] **Step 3: Wiki** — `docs/wiki/modules/server.md`: маршруты К6; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 3: Модуль плеера `tts_player/server_api.py`

**Goal:** плеер берёт активные сессии, страницы сообщений и текст сообщения у одного сервера.

**Files:**
- Create: `tts_player/server_api.py`, `docs/wiki/modules/server-api.md`
- Test: `tests/test_server_api.py` — player-unit — `python3 -m unittest tests.test_server_api`

**Wiki:** docs/wiki/modules/server-api.md (новая страница)

**Contract:** читающая сторона К6 — интерфейс, который зовёт клиент в срезе К5

```python
@dataclass(frozen=True)
class SessionInfo:  session_id: str; cwd: str | None; harness: str; at: str
@dataclass(frozen=True)
class MessageInfo:  id: int; kind: str; at: str
@dataclass(frozen=True)
class Page:         items: list[MessageInfo]; iterator: str | None; prev_iterator: str | None; done: bool
@dataclass(frozen=True)
class Message:      id: int; session_id: str; kind: str; text: str; at: str

class ServerError(Exception): ...          # нет связи, тайм-аут, ответ не 200 и не 404, битый JSON

class ServerApi:
    def __init__(self, url: str, *, timeout: float = 5.0) -> None   # url — http://хост:порт, как у EventStream
    def sessions(self) -> list[SessionInfo]
    def messages(self, session_id: str, iterator: str | None = None, limit: int | None = None) -> Page | None  # None — 404
    def message(self, session_id: str, message_id: int) -> Message | None                                  # None — 404
```

**Acceptance Criteria:**
- [ ] ответы заглушки разбираются в датаклассы; `session_id` с `/` и пробелами кодируется в пути
- [ ] 404 → `None`; 400, 500, обрыв, тайм-аут, битый JSON → `ServerError` с причиной
- [ ] `iterator` и `limit` уходят в запрос как есть, без них — не уходят
- [ ] адрес с путём, запросом или не `http://` → `ValueError`, как у `EventStream`

**Verify:** `python3 -m unittest tests.test_server_api` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — заглушка на `http.server` в процессе теста; первой строкой модуля — `import tests`.
- [ ] **Step 2: Implement** — `http.client` или `urllib.request`; проверку адреса взять у `tts_player/sse_client.py`, не
  копировать.
- [ ] **Step 3: Wiki** — новая страница, затем `docs/tools/wiki.py index` и `docs/tools/wiki.py check`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 4: Приёмка через стык — закрытая и снова открытая сессия, страницы, текст

**Goal:** против сервера в compose: закрытие не стирает, `--resume` возвращает сессию, плеер листает её и получает
текст.

**Files:**
- Create: `tests/test_paging_joint.py`
- Modify: `tests/test_sse_joint.py`, `tests/test_hook_joint.py` (`message.created` без текста; текст — через
  `ServerApi.message`), `docs/wiki/testing/running-tests.md`
- Test: joint — команда из **Test layers**

**Wiki:** docs/wiki/testing/running-tests.md

**Contract:** К6 через стык; своего артефакта у задачи нет — она проверяет артефакт К6 из Task 2 модулем из Task 3.

**Acceptance Criteria:**
- [ ] без `TTS_SERVER_URL` тесты пропускаются
- [ ] 12 сообщений по К2, `DELETE /sessions/{sid}`: сессии нет в `ServerApi.sessions()`, но `messages()` её листает;
  `POST /sessions` с той же сессией → снова в `sessions()`, `session.opened` в потоке
- [ ] страницы: самые новые 10, затем 2 и `done`; `message()` возвращает тот текст, что отправлен
- [ ] в потоке К3 `message.created` без `text`; тест хука сверяет текст ответа через `ServerApi.message`
- [ ] тесты убирают свои сессии там, где это ещё имеет смысл (закрытие), без ложных падений уборки

**Verify:** команда joint из **Test layers** → `OK`

**Steps:**

- [ ] **Step 1: Write the joint tests** — общий помощник `tests/server_joint.py`.
- [ ] **Step 2: Run** — команда joint; после неё нет контейнеров, образа `tts-server:joint` и временных каталогов.
- [ ] **Step 3: Wiki** — `docs/wiki/testing/running-tests.md`; поднять `verified`.
- [ ] **Step 4: Commit** — файлы задачи, по путям.
