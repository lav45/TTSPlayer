# Серверы → ядро плеера (К7) — план реализации

**Status:** accepted

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers-extended-cc:subagent-driven-development (recommended) or superpowers-extended-cc:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** плеер получает активные сессии и сообщения с серверов из своих настроек (К3 + К6), скачивает текст сообщения,
когда оно начинает звучать, хранит кэш по сроку и количеству; старый вход (HTTP API плеера, `tts-player-hook`, демон)
убран, `install.sh client` ставит клиент и TTS сервис.

**Architecture:** `tts_player/server_feed.py` — по одному потоку на сервер: `EventStream` (К3) и `ServerApi` (К6),
вызовы ядра — в цикле GLib через `FeedPort`. Ядро (`Player`) реализует `FeedPort` вместо `ApiPlayer`: сессия — пара
(сервер, `session_id`), сообщение без текста до прослушивания; текст — `ServerFeed.fetch_text`, затем синтез (К5).
Настройки — список серверов и сроки хранения кэша текста и озвучки.

**Tech Stack:** Python 3.12 хоста, стандартная библиотека и GTK; модули `sse_client`, `server_api`, `tts_client` уже
есть.

**Test layers:** player-unit — источник с заглушками сервера, ядро с заглушкой источника, окно —
`python3 -m unittest discover -s tests`; feed-joint — `ServerFeed` и ядро против сервера в compose —
`(export COMPOSE_PROJECT_NAME=tts-server-joint TTS_SERVER_IMAGE=tts-server:joint TTS_SERVER_PORT=18737 XDG_DATA_HOME="$(mktemp -d)" CLAUDE_PROJECTS_DIR="$(mktemp -d)"; trap '(cd server && docker compose down --rmi all); rm -rf "$XDG_DATA_HOME" "$CLAUDE_PROJECTS_DIR"' EXIT; (cd server && docker compose up -d --build) && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_feed_joint)`.

**Slice:** К7. Серверы → ядро плеера: источник сессий и сообщений — последний: вход данных плеера с серверов вместо его
HTTP API, настройки серверов и хранения, `install.sh client`, удаление старого кода.

**Next slices (not planned here):** none — this is the map's last slice

**Spec:** docs/superpowers/specs/2026-12-19-server-tts-client/design.md

**Assumptions:**
- `EventStream`, `ServerApi` и `TtsClient` проверены стыками своих срезов — не рискованно.
- Ядро `Player` держит очереди по сессиям (`Sessions`, `MessageQueue`) и сохраняет их в `messages.json`; сессия станет
  парой (сервер, id), сообщение — с номером на сервере и без текста до прослушивания: это переделка модели данных,
  поэтому задача ядра — самая крупная и идёт на сильной модели.
- Живая установка (`master`) не меняется до слияния; `install.sh client` проверяется во временном `HOME` с заглушками.
- `hook_command.py` запускает демон claude-tts на SessionStart — убирается вместе со старым хуком (карта, К5).

## Global Constraints

- Сессия в плеере — (адрес сервера, `session_id`); номер сообщения уникален в пределах сервера (карта).
- Плеер на сервере ничего не удаляет и не меняет; прослушанное и закрытое убирает только у себя (карта).
- Текст сообщения скачивается, когда оно начинает звучать; следующее — по ходу прослушивания (карта, К6).
- Клиент помнит номера убранных у себя сообщений каждого сервера; `stream.reset` — кэш этого сервера забыт (карта).
- Без связи плеер показывает и играет закэшированное (карта).
- Хранение в плеере: кэш текста и озвучка — каждое по количеству и по времени (карта); значения по умолчанию — 500
  сообщений и 30 дней для текста, 200 сообщений и 7 дней для озвучки (решение плана).
- Python 3.12 хоста, стандартная библиотека и GTK; живые `~/.claude`, `~/.claude-tts`, порт 8737 и `master` не
  трогаются.

**User decisions (already made):**
- Список SSE-серверов в настройках, обычно один (2026-12-19).
- Поля «Адрес / Порт API плеера» уходят из настроек (карта).
- Активные сессии; закрытые не загружаются (2026-12-19).
- Выбор сессии по вводу (⏩) остаётся (карта).
- `install.sh client` — клиент, контейнер TTS сервиса, папка голосов с Supertonic (карта).

---

### Task 1: Источник серверов `ServerFeed`

**Goal:** плеер держит связь с каждым сервером из настроек и переводит К3/К6 в вызовы ядра.

**Files:**
- Create: `tts_player/server_feed.py`, `docs/wiki/modules/server-feed.md`
- Test: `tests/test_server_feed.py` — player-unit — `python3 -m unittest tests.test_server_feed`

**Wiki:** docs/wiki/modules/server-feed.md (новая страница)

**Contract:** К7

```python
class FeedPort(Protocol):          # что источник серверов зовёт у ядра плеера, в главном цикле GLib
    def session_opened(self, server: str, session: SessionInfo) -> None
    def session_closed(self, server: str, session_id: str) -> None
    def session_selected(self, server: str, session_id: str) -> None
    def messages_listed(self, server: str, session_id: str, items: list[MessageInfo], older_done: bool) -> None
    def message_created(self, server: str, session_id: str, item: MessageInfo) -> None
    def server_reset(self, server: str, epoch_changed: bool) -> None
        # stream.reset: кэш этого сервера забыт; epoch_changed — хранилище сервера пересоздано, номера прослушанных забыты

class ServerFeed:                  # что ядро плеера зовёт у источника
    def __init__(self, servers: list[str], port: FeedPort, cursor_file: Path) -> None
        # адреса из настроек плеера; курсоры серверов — в файле рядом с кэшем ядра (messages.json)
    def set_servers(self, servers: list[str]) -> None
    def older(self, server: str, session_id: str) -> None            # следующая страница назад → messages_listed
    def fetch_text(self, server: str, session_id: str, message_id: int,
                   on_text: Callable[[str | None], None]) -> None    # None — сообщения нет (404) или нет связи
    def stop(self) -> None
```

**Acceptance Criteria:**
- [ ] при первом подключении к серверу — `GET /sessions`, `session_opened` по каждой, затем поток К3 с курсора после
  состояния; курсор каждого сервера сохраняется между запусками
- [ ] события К3 приходят в `FeedPort` в цикле GLib: `session.opened/closed/selected`, `message.created`; `stream.reset`
  → `server_reset` и заново `GET /sessions`
- [ ] `older` отдаёт следующую страницу назад через `messages_listed`; `fetch_text` зовёт `on_text` с текстом, `None`
  при 404 или без связи, в цикле GLib
- [ ] два сервера работают независимо; `set_servers` добавляет и убирает серверы на лету (убранный — `server_reset`)
- [ ] сервер недоступен — повтор подключения, плеер не замирает; `stop` завершает все потоки меньше чем за 1 с

**Verify:** `python3 -m unittest tests.test_server_feed` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — заглушка сервера на `http.server` (SSE + К6), `FeedPort` — запись вызовов.
- [ ] **Step 2: Implement** — поверх `EventStream` и `ServerApi`; GLib.idle_add для вызовов ядра.
- [ ] **Step 3: Wiki** — новая страница, `index`, `check`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 2: Ядро плеера — `FeedPort` вместо HTTP API

**Goal:** ядро показывает и играет сессии серверов: сообщения без текста, текст — по прослушиванию, кэш — по срокам.

**Files:**
- Modify: `tts_player/player.py`, `tts_player/sessions.py`, `tts_player/queue.py`, `tts_player/model.py`,
  `tts_player/saved_messages.py`, `tts_player/player_settings.py`, `tts_player/__main__.py`
- Test: `tests/test_player.py` и соседние — player-unit — `python3 -m unittest discover -s tests`

**Wiki:** docs/wiki/modules/player-core.md, docs/wiki/modules/synthesis-and-storage.md,
docs/wiki/modules/settings-and-runtime.md

**Contract:** читающая сторона К7 в ядре — `Player` реализует `FeedPort` из Task 1 (своего артефакта нет).

**Acceptance Criteria:**
- [ ] `session_opened` → сессия в списке (имя — папка `cwd`); `session_closed` → сессия убрана у себя;
  `session_selected` при ⏩ → переход, как сейчас при вводе
- [ ] `message_created`/`messages_listed` → сообщения в очереди сессии без текста; при начале проигрывания —
  `fetch_text`, затем синтез по предложениям (К5); следующее сообщение подтягивается заранее
- [ ] прослушанное до конца сообщение убирается из кэша, его номер запоминается; после `server_reset` или перезапуска
  прослушанное не возвращается
- [ ] открытие сессии показывает последнюю страницу; прокрутка вверх запрашивает `older`
- [ ] без связи играет закэшированное; `fetch_text` → `None` — сообщение помечено «нет текста», очередь идёт дальше
- [ ] кэш текста и озвучки чистится по количеству и времени из настроек (значения по умолчанию — из Global Constraints)
- [ ] замена устаревших сообщений и сброс очереди — как сейчас у ядра (поведение не меняется)

**Verify:** `python3 -m unittest discover -s tests` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — ядро с заглушкой `ServerFeed`.
- [ ] **Step 2: Implement** — модель сессии (сервер, id), сообщение с номером и без текста; `messages.json` — новый вид
  с переносом старого файла или без него (старые сообщения демона не переносятся — записать в вики).
- [ ] **Step 3: Wiki** — страницы из **Wiki**; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 3: Настройки — серверы и хранение; поля API убраны

**Goal:** в настройках плеера — список серверов (добавить, убрать) и сроки хранения кэша текста и озвучки.

**Files:**
- Modify: `tts_player/window.py`, `tts_player/view.py`, `tts_player/player_settings.py`, `tests/gui_window_cases.py`
- Test: `tests/test_view.py`, `tests/test_window_gui.py`, `tests/test_player_settings.py` — player-unit —
  `python3 -m unittest tests.test_view tests.test_window_gui tests.test_player_settings`

**Wiki:** docs/wiki/modules/window-and-view.md, docs/wiki/modules/settings-and-runtime.md

**Contract:** настройки, которые читает `ServerFeed.set_servers` и ядро (своего артефакта нет).

**Acceptance Criteria:**
- [ ] список серверов: добавить адрес (проверка — `parse_server_address`, неверный → строка ошибки), убрать любой;
  «Сохранить» зовёт `set_servers`
- [ ] хранение: текст — количество и дни, озвучка — количество и дни; сохраняются и применяются без перезапуска
- [ ] полей «Адрес API плеера» и «Порт API плеера» нет
- [ ] ширина экрана ≤ 420 (тест ширины проходит)

**Verify:** `python3 -m unittest tests.test_view tests.test_window_gui tests.test_player_settings` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — случаи окна под broadwayd.
- [ ] **Step 2: Implement**.
- [ ] **Step 3: Wiki** — страницы из **Wiki**; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 4: Старый вход убран, `install.sh client`

**Goal:** плеер больше ничего не слушает; старый хук, демон и форк не ставятся и не зовутся; `install.sh client` ставит
клиент и TTS сервис.

**Files:**
- Delete: `tts_player/api_server.py`, `tts_player/player_api.py`, `tts_player/session_command.py`,
  `tts_player/hook_command.py`, `bin/tts-player-hook`, команда `sink` и всё, что после этого никто не зовёт (и их тесты,
  страницы вики — перенести факты или удалить)
- Modify: `install.sh`, `uninstall.sh`, `bin/tts-player`, `README.md`, `tts_player/claude_settings.py` (маркер старого
  хука — только для уборки), `tests/test_install_server.py` или новый `tests/test_install_client.py`
- Test: player-unit — `python3 -m unittest discover -s tests`

**Wiki:** docs/wiki/install/install-script.md, docs/wiki/install/uninstall-script.md, docs/wiki/install/launcher.md,
docs/wiki/integrations/claude-code-hooks.md, docs/wiki/integrations/claude-code-tts.md, docs/wiki/modules/player-api.md

**Contract:** командная строка ролей установщика (своего артефакта стыка нет):

```bash
./install.sh client            # пакеты GTK/GStreamer, Python, ссылки bin/tts-player, контейнер TTS сервиса (tts/.env,
                               # сервис systemd tts-service, папка голосов; supertonic-3 скачивается через каталог, если голосов нет),
                               # старые хуки tts-player-hook убираются из ~/.claude/settings.json
./install.sh server client     # обе роли
./uninstall.sh client          # сервис TTS остановлен и снят, ссылки убраны; --purge — и папка голосов
```

**Acceptance Criteria:**
- [ ] в коде плеера нет HTTP-сервера, нет вызовов демона claude-tts и форка; `git grep` по удалённым именам пуст, кроме
  уборки старых хуков
- [ ] `install.sh client` во временном `HOME` с заглушками `docker`, `systemctl`, `apt-get`/`brew`: ссылка `tts-player`,
  сервис `tts-service` (link, enable, restart, сборка образа), хуки `tts-player-hook` убраны, чужие хуки на месте,
  claude-tts не ставится
- [ ] `install.sh server client` делает обе роли; `uninstall.sh client` снимает свою
- [ ] `install.sh` без роли — ошибка с подсказкой ролей (или роль `client` по умолчанию — выбрать и записать в вики)
- [ ] README описывает новую схему: сервер, TTS сервис, клиент, установка ролями
- [ ] полный `python3 -m unittest discover -s tests` зелёный

**Verify:** `python3 -m unittest discover -s tests` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — установщик с заглушками, как `tests/test_install_server.py`.
- [ ] **Step 2: Implement** — удалить старый вход, переписать роль клиента.
- [ ] **Step 3: Wiki** — страницы из **Wiki**: перенести факты, удалённые страницы убрать из индекса; `check`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 5: Приёмка через стык — плеер против сервера в compose

**Goal:** ядро плеера с настоящим `ServerFeed` получает сессию и сообщения с сервера в контейнере, скачивает текст при
проигрывании и не возвращает прослушанное после переподключения.

**Files:**
- Create: `tests/test_feed_joint.py`
- Modify: `docs/wiki/testing/running-tests.md`
- Test: feed-joint — команда из **Test layers**

**Wiki:** docs/wiki/testing/running-tests.md

**Contract:** К7 через стык; своего артефакта у задачи нет.

**Acceptance Criteria:**
- [ ] без `TTS_SERVER_URL` пропускается
- [ ] сессия и 12 сообщений по К2 → в ядре сессия и сообщения без текста; проигрывание первого → `fetch_text` отдаёт
  отправленный текст (синтез — заглушка `TtsClient`)
- [ ] прослушанное убрано у себя и не возвращается после перезапуска источника; на сервере сообщения остались
- [ ] `DELETE /sessions/{sid}` → сессия ушла из ядра; `POST /sessions` снова → вернулась с историей
- [ ] после команды нет контейнеров, образа и временных каталогов

**Verify:** команда feed-joint из **Test layers** → `OK`

**Steps:**

- [ ] **Step 1: Write the joint test**.
- [ ] **Step 2: Run** — команда feed-joint.
- [ ] **Step 3: Wiki** — `running-tests.md`; поднять `verified`.
- [ ] **Step 4: Commit** — файлы задачи, по путям.
