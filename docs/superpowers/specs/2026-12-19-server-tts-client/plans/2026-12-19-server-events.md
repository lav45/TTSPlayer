# Сервер → клиент: поток событий SSE (К3) — план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers-extended-cc:subagent-driven-development (recommended) or superpowers-extended-cc:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** сервер отдаёт журнал событий по `GET /events` (SSE) с курсором `Last-Event-ID`, а клиентский модуль на stdlib
читает этот поток, переподключается и продолжает со своего курсора.

**Architecture:** `Store` получает текущее состояние, ожидание новых событий и дописывание папки сессии (решение карты
по К2); `api.Handler` — маршрут `GET /events`, который держит соединение и пишет события по мере появления. Читающая
сторона — модуль плеера `tts_player/sse_client.py` на стандартной библиотеке хоста (Python 3.12): разбор потока,
повторное подключение с `Last-Event-ID`. Кэш, окно и озвучка клиента — не этот срез.

**Tech Stack:** Python 3.15 в контейнере сервера и Python 3.12 хоста у клиента; только стандартная библиотека
(`http.server`, `threading`, `http.client`, `json`). Новых зависимостей нет.

**Test layers:** server-unit — хранилище и маршруты сервера в процессе, `unittest` —
`docker build --target test -t tts-server:test server && docker run --rm tts-server:test`; player-unit — модуль чтения
SSE против заглушки сервера в процессе теста — `python3 -m unittest tests.test_sse_client`; sse-joint — модуль чтения на
хосте против настоящего сервера в compose —
`cd server && TTS_SERVER_PORT=18737 docker compose up -d --build && cd .. && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_sse_joint; (cd server && TTS_SERVER_PORT=18737 docker compose down)`
(без `TTS_SERVER_URL` тест пропускается).

**Slice:** К3. Сервер → клиент: поток событий SSE — читает журнал событий, который заложил К2; без него клиенту нечего
показывать.

**Next slices (not planned here), in build order:**
1. К1. Хук Claude Code → сервер — переводит события хука в операции хранилища; разбор transcript переносится из форка;
   переключение хуков в `install.sh server`.
2. К5. Клиент → TTS сервис: синтез — клиент начинает озвучивать, когда уже получает сообщения по К3;
   `install.sh client`.

**Spec:** docs/superpowers/specs/2026-12-19-server-tts-client/design.md

**Assumptions:**
- `ThreadingHTTPServer` держит долгий ответ в своём потоке, не мешая другим запросам — так устроен `notify` (SSE на
  `http.server`) — не рискованно.
- `ThreadingMixIn.server_close()` ждёт потоки запросов (`block_on_close`): открытый поток событий не должен держать
  остановку — рискованно, закрыто приёмочным критерием Task 2 (SIGTERM при подключённом клиенте).
- `http.client` на Python 3.12 читает ответ без `Content-Length` построчно до закрытия соединения — стандартное
  поведение, проверяется тестами Task 3.
- Плеер-набор тестов имеет известный исходный провал
  `gui_window_cases.test_long_voice_description_does_not_widen_window` (решение карты: чинится в срезе клиента) — новые
  тесты запускаются своими модулями.
- Порт 8737 занят живым плеером; проверка через compose — на порту 18737.

## Global Constraints

- Python 3.15 и только стандартная библиотека в `server/`; клиентский модуль — стандартная библиотека Python хоста
  (3.12).
- Номер события — `<эпоха>:<n>`; `stream.reset` без `id`; `retry: 3000` первой строкой потока; `: ping` раз в 15 с.
- Имена событий `{entity}.{action}`, поле сессии — `session_id`. Событий `message.deleted` нет (контракт удаления снят).
- Клиент на сервере ничего не удаляет и не меняет; несколько клиентов читают одновременно, каждый своим курсором.
- Текущее состояние (без `Last-Event-ID` и после `stream.reset`) — открытые сессии и их сообщения по порядку номеров;
  закрытая сессия и `session.selected` в него не входят.

**User decisions (already made):**
- Сервер — ведущая копия, клиенты — ведомые: клиент удаляет только у себя; клиентов может быть несколько, у каждого свой
  курсор (2026-12-19).
- Сервер хранит то, что ему передали: повторный `POST /sessions` дописывает папку и источник и шлёт `session.opened` с
  ними (2026-12-19).
- Чтение SSE в клиенте — свой код на stdlib вместо httpx-sse и подобных (карта).
- Закрытая агентом сессия удаляется сразу вместе с сообщениями (карта).

---

### Task 1: Хранилище — дописывание сессии, текущее состояние, ожидание событий

**Goal:** `Store` дописывает папку и источник известной сессии, отдаёт текущее состояние и ждёт новых событий.

**Files:**
- Modify: `server/tts_server/store.py`, `server/tts_server/api.py` (`open_session` — ответ 200 у бывшей сессии остаётся)
- Test: `server/tests/test_store.py`, `server/tests/test_api.py` — server-unit —
  `docker build --target test -t tts-server:test server && docker run --rm tts-server:test`

**Wiki:** docs/wiki/modules/server.md

**Contract:** внутренний интерфейс хранилища, его зовёт маршрут `GET /events` (Task 2) и маршрут `POST /sessions`

```
class Store:
    def open_session(self, session_id: str, cwd: str | None, harness: str) -> bool
        # True — создана; False — была: cwd (не None) и harness (не "unknown"), отличные от хранимых, записываются,
        # и тогда — новое session.opened {session_id, cwd, harness, at} с полными полями; ничего нового — без события
    def state(self) -> tuple[list[Event], int]
        # текущее состояние: для каждой открытой сессии её последнее session.opened, затем message.created её
        # сообщений; всё — по возрастанию n; второе — последний номер журнала на тот же момент (под одной блокировкой)
    def wait_after(self, n: int, timeout: float) -> list[Event]
        # события с номером > n; если их нет — ждёт первое новое не дольше timeout секунд; не дождался — []
    def wake(self) -> None
        # будит все wait_after (они возвращают, что есть) — для остановки сервера
```

**Acceptance Criteria:**
- [ ] сессия, открытая сообщением (`cwd` None, harness `unknown`), после `open_session(sid, "/p", "claude-code")` имеет
  cwd `/p` и harness `claude-code`, в журнале новое `session.opened` с ними, вызов вернул `False`
- [ ] повторный `open_session` с теми же значениями или с `cwd=None` и harness `unknown` не пишет события
- [ ] `POST /sessions` на бывшую сессию с новой папкой отвечает 200, и `events_after` показывает `session.opened` с
  папкой
- [ ] `state()` не содержит закрытых сессий, их сообщений и `session.selected`; у дописанной сессии — только последнее
  `session.opened`; номера возрастают; второе значение равно номеру последнего события журнала
- [ ] `wait_after(n, 5)` возвращает событие, записанное другим потоком через 0,2 с, раньше чем через 1 с
- [ ] `wait_after(last, 0.2)` без новых событий возвращает `[]` через ~0,2 с; `wake()` прерывает ожидание с таймаутом 5
  с меньше чем за 1 с

**Verify:** `docker build --target test -t tts-server:test server && docker run --rm tts-server:test` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — по критериям выше, на временных файлах; ожидание проверять потоком, не `sleep` в коде.
- [ ] **Step 2: Implement** — против интерфейса выше; уведомление ждущих — после фиксации транзакции, иначе ждущий
  прочитает журнал без нового события.
- [ ] **Step 3: Wiki** — `docs/wiki/modules/server.md`: новые методы и правило дописывания; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 2: Маршрут `GET /events`

**Goal:** сервер отдаёт поток событий по К3 с курсором `Last-Event-ID`, пингами и сбросом.

**Files:**
- Modify: `server/tts_server/api.py`, `server/tts_server/__main__.py` (остановка будит потоки событий)
- Test: `server/tests/test_api.py` (или новый `server/tests/test_events.py`), `server/tests/test_config.py` —
  server-unit — `docker build --target test -t tts-server:test server && docker run --rm tts-server:test`

**Wiki:** docs/wiki/modules/server.md

**Contract:** К3 — как в карте

```http
GET /events
Last-Event-ID: 7f3a…:41          # нет заголовка — текущее состояние
→ 200 text/event-stream
```

```
retry: 3000

id: 7f3a…:42
event: session.opened
data: {"session_id": "…", "cwd": "/home/…/proj", "harness": "claude-code", "at": "2026-12-19T10:00:00+01:00"}

id: 7f3a…:43
event: message.created
data: {"id": 43, "session_id": "…", "kind": "reply", "text": "…", "at": "…"}

id: 7f3a…:44
event: session.selected
data: {"session_id": "…"}

id: 7f3a…:45
event: session.closed
data: {"session_id": "…"}

event: stream.reset              # эпоха из Last-Event-ID не совпала; следом — всё текущее состояние
data: {}

: ping                           # раз в 15 с
```

Правила курсора (решения карты и этого плана):
- нет `Last-Event-ID` — текущее состояние (`Store.state()`), затем новые события после второго значения `state()`;
- `<своя эпоха>:<n>`, `n` не больше последнего номера — события после `n` (`events_after`), затем новые;
- чужая эпоха, заголовок не разбирается (`<эпоха>:<n>` с целым `n ≥ 0`) или `n` больше последнего номера —
  `stream.reset`, затем текущее состояние, затем новые;
- заголовки ответа: `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache`, без `Content-Length`;
  `data` — JSON одной строкой, `ensure_ascii=False`.

**Acceptance Criteria:**
- [ ] первая строка потока — `retry: 3000`
- [ ] без заголовка клиент получает открытые сессии и их сообщения с `id` вида `<эпоха>:<n>`, закрытых и
  `session.selected` нет
- [ ] с `Last-Event-ID` своей эпохи — ровно события после него, по порядку
- [ ] `POST /sessions/{sid}/messages` при открытом потоке доходит до клиента как `message.created` меньше чем за 1 с
- [ ] два одновременных клиента с разными курсорами получают каждый свои события; чтение одного не меняет поток другого
- [ ] чужая эпоха, мусор в заголовке и номер больше последнего — `event: stream.reset` без `id`, `data: {}`, затем
  состояние
- [ ] при интервале пинга, уменьшенном в тесте, без событий приходит строка `: ping`
- [ ] клиент, закрывший соединение, не оставляет поток сервера писать в никуда (поток завершается после ближайшей
  записи)
- [ ] процесс `serve` с подключённым клиентом потока по SIGTERM выходит с 0 меньше чем за 5 с
- [ ] маршруты К2 работают, пока открыт поток событий (запрос не ждёт поток)

**Verify:** `docker build --target test -t tts-server:test server && docker run --rm tts-server:test` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — по критериям выше: настоящий сервер в процессе теста на свободном порту, чтение потока
  `http.client`; интервал пинга задаётся тестом (атрибут класса или параметр `make_server`), по умолчанию 15 с.
- [ ] **Step 2: Implement** — маршрут в таблице `ROUTES`; ожидание — `Store.wait_after` с таймаутом пинга; ошибка записи
  (`BrokenPipeError`, `ConnectionResetError`) — конец потока без строки в stderr; остановка сервера — `Store.wake()` и
  флаг остановки, чтобы `server_close()` не ждал потоки событий.
- [ ] **Step 3: Wiki** — `docs/wiki/modules/server.md`: раздел потока событий (курсор, сброс, пинг); поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 3: Клиентский модуль чтения SSE

**Goal:** `tts_player/sse_client.py` читает поток К3 одного сервера, помнит курсор и переподключается с ним.

**Files:**
- Create: `tts_player/sse_client.py`, `docs/wiki/modules/sse-client.md`
- Test: `tests/test_sse_client.py` — player-unit — `python3 -m unittest tests.test_sse_client`

**Wiki:** docs/wiki/modules/sse-client.md (новая страница)

**Contract:** читающая сторона К3 — интерфейс, который позже зовёт клиент (кэш и окно — следующие срезы)

```python
EVENT_TYPES = ("session.opened", "message.created", "session.selected", "session.closed", "stream.reset")

@dataclass(frozen=True)
class ServerEvent:
    id: str | None        # "<эпоха>:<n>"; у stream.reset — None
    type: str             # один из EVENT_TYPES
    data: dict

class EventStream:
    def __init__(self, url: str, last_event_id: str | None = None, *, read_timeout: float = 45.0) -> None
        # url — адрес сервера, например "http://127.0.0.1:8737"; поток — GET {url}/events
    last_event_id: str | None     # id последнего отданного события; шлётся как Last-Event-ID при подключении
    retry_ms: int                 # из строки retry:, до неё — 3000
    def follow(self, stop: threading.Event) -> Iterator[ServerEvent]
        # подключается, отдаёт события; обрыв, ошибка соединения, ответ не 200 или тишина дольше read_timeout —
        # пауза retry_ms (прерывается stop) и новое подключение с last_event_id; stop выставлен — итератор кончается
```

**Acceptance Criteria:**
- [ ] события потока заглушки приходят как `ServerEvent` с `id`, `type` и разобранным `data`; `: ping` не порождает
  событий
- [ ] `data` из нескольких строк `data:` склеивается переводом строки, как в стандарте SSE
- [ ] после обрыва соединения следующий запрос несёт `Last-Event-ID` последнего отданного события
- [ ] `retry: 500` меняет паузу перед повторным подключением
- [ ] событие неизвестного типа и битый JSON в `data` пропускаются со строкой в журнале (`logging`), поток продолжается
- [ ] сервер недоступен — `follow` не бросает исключение, а повторяет подключение; `stop.set()` завершает итератор
  меньше чем за 1 с, в том числе во время паузы и во время ожидания данных
- [ ] тишина дольше `read_timeout` (в тесте — 0,5 с) ведёт к новому подключению
- [ ] `stream.reset` отдаётся как событие с `id` None и не меняет `last_event_id`

**Verify:** `python3 -m unittest tests.test_sse_client` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — заглушка сервера SSE в процессе теста (`http.server` на свободном порту), которая
  отдаёт заданные куски потока и запоминает заголовки запросов; первой строкой модуля тестов — `import tests`.
- [ ] **Step 2: Implement** — против интерфейса выше, `http.client`, разбор `id`/`event`/`data`/`retry` по стандарту SSE
  (пустая строка завершает событие, строка с `:` в начале — комментарий).
- [ ] **Step 3: Wiki** — новая страница `docs/wiki/modules/sse-client.md` (`sources`: модуль и тест), затем
  `docs/tools/wiki.py index` и `docs/tools/wiki.py check`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 4: Приёмка через стык — клиентский модуль против сервера в compose

**Goal:** модуль чтения на хосте получает события настоящего сервера в контейнере, продолжает с курсора и видит сброс.

**Files:**
- Create: `tests/test_sse_joint.py`
- Modify: `docs/wiki/testing/running-tests.md` (как запустить тест стыка)
- Test: `tests/test_sse_joint.py` — sse-joint — команда из **Test layers**

**Wiki:** docs/wiki/testing/running-tests.md

**Contract:** К3 через стык; своего артефакта у задачи нет — она проверяет артефакт К3 из Task 2 модулем из Task 3.

**Acceptance Criteria:**
- [ ] без `TTS_SERVER_URL` тест пропускается (`skipped`), с ним — выполняется
- [ ] сессия и сообщение, отправленные по К2 (`urllib.request`), приходят через `EventStream.follow` как
  `session.opened` и `message.created` с тем же текстом
- [ ] второй `EventStream` с `last_event_id` первого получает только события, отправленные после этого номера
- [ ] `EventStream` с `last_event_id` чужой эпохи получает первым `stream.reset`, затем состояние
- [ ] `POST /sessions` бывшей сессии с папкой приходит как `session.opened` с этой папкой
- [ ] тест убирает за собой свои сессии (`DELETE /sessions/{sid}`)

**Verify:** команда sse-joint из **Test layers** → `OK`; без `TTS_SERVER_URL`:
`python3 -m unittest tests.test_sse_joint` → `OK (skipped=…)`

**Steps:**

- [ ] **Step 1: Write the joint test** — по критериям выше; идентификаторы сессий — уникальные на запуск.
- [ ] **Step 2: Run against compose** — команда sse-joint; данные compose ветки — в каталоге по умолчанию
  `~/.local/share/tts/server`; после проверки контейнер, образ и этот каталог убрать (их в ветке до среза не было).
- [ ] **Step 3: Wiki** — `docs/wiki/testing/running-tests.md`: тест стыка и его команда; поднять `verified`.
- [ ] **Step 4: Commit** — файлы задачи, по путям.
