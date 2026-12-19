# TTS сервис: синтез и каталог голосов (К5) — план реализации

**Status:** accepted

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers-extended-cc:subagent-driven-development (recommended) or superpowers-extended-cc:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** TTS сервис в Docker синтезирует речь голосами Supertonic и управляет папкой голосов (каталог, скачать,
удалить); плеер озвучивает сообщения через него вместо демона claude-tts и показывает голоса в настройках.

**Architecture:** новый каталог `tts/` — пакет `tts_service` (Python 3.15, `http.server`, `sherpa-onnx`, ffmpeg) по
устройству `server/`: `Dockerfile` со стадиями `app`/`test`, `compose.yaml`, `.env`, сервис systemd. Синтез, скорость
(atempo) и громкость (−16 dBFS) переносятся из форка claude-code-tts (`sherpa_speak.py`, `level.py`, `audio.py`).
Клиентская сторона — `tts_player/tts_client.py` и подготовка текста (`filter.py`, `split_sentences` форка) в плеере;
ядро плеера синтезирует через неё, а демон, его очередь и воркеры синтеза уходят.

**Tech Stack:** Python 3.15 + `sherpa-onnx` 2.0.4 (колесо cp315 manylinux проверено `pip download`) + ffmpeg (apt) в
контейнере; Python 3.12 хоста и стандартная библиотека в плеере; GTK окна плеера.

**Test layers:** tts-unit — сервис в процессе с подменённым движком и заглушкой GitHub —
`docker build --target test -t tts-service:test tts && docker run --rm --label owner=claude-code --name claude-tts-service-unit tts-service:test`;
player-unit — модуль клиента, подготовка текста, ядро и экран настроек — `python3 -m unittest discover -s tests`;
tts-joint — модуль клиента против сервиса в compose с настоящим голосом Supertonic —
`(export COMPOSE_PROJECT_NAME=tts-service-joint TTS_SERVICE_IMAGE=tts-service:joint TTS_SERVICE_PORT=18738 TTS_VOICES_DIR="$(mktemp -d)"; trap '(cd tts && docker compose down --rmi all); rm -rf "$TTS_VOICES_DIR"' EXIT; cp -r ~/.claude-tts/sherpa-models/supertonic-3 "$TTS_VOICES_DIR/"; (cd tts && docker compose up -d --build) && TTS_SERVICE_URL=http://127.0.0.1:18738 python3 -m unittest tests.test_tts_joint)`.

**Slice:** К5. Клиент → TTS сервис: синтез — клиент берёт активные сессии и сообщения по К6, события по К3 и озвучивает;
каталог голосов.

**Next slices (not planned here), in build order:**
1. К7. Серверы → ядро плеера: источник сессий и сообщений — последний: вход данных плеера с серверов вместо его HTTP
   API, настройки серверов и хранения, `install.sh client`, удаление старого кода.

**Spec:** docs/superpowers/specs/2026-12-19-server-tts-client/design.md

**Assumptions:**
- `sherpa-onnx` есть колесом для Python 3.15 (`sherpa_onnx-2.0.4-cp315-…manylinux…x86_64.whl`, проверено в
  `python:3.15-slim`); поддержку Supertonic (`OfflineTtsSupertonicModelConfig`, которой пользуется форк) Task 1
  проверяет первым тестом с настоящей моделью — рискованно, проверка в Task 1.
- Голос Supertonic 3 для проверок лежит у пользователя в `~/.claude-tts/sherpa-models/supertonic-3` — копируется во
  временную папку, живая не трогается.
- Каталог — API GitHub `repos/k2-fsa/sherpa-onnx/releases/tags/tts-models`, ассеты с `supertonic` в имени (сейчас два,
  проверено запросом); в тестах — заглушка с подменой базового адреса.
- macOS: Docker Desktop монтирует папки хоста так же — проверяется при установке у друзей, не в этом срезе.
- Известный провал `test_long_voice_description_does_not_widen_window` — экран настроек меняется в Task 5: тест должен
  пройти после него (поля API уходят в К7; если ширину даёт другое — чинится здесь).

## Global Constraints

- Сервис слушает `127.0.0.1:8738` на хосте (`.env`), внутри контейнера `0.0.0.0:8738`; папка голосов
  `${XDG_DATA_HOME:-~/.local/share}/tts/voices` → `/voices` на запись.
- Один `/synthesize` — одно предложение; текст режет и чистит клиент; скорость и громкость применяет сервис.
- Голос — папка с `tts.json` и `voice.bin`; другие папки пропускаются со строкой в журнале.
- Скачивание: во временную папку рядом и переименование целиком; при сбое папка голосов не меняется.
- Python 3.15 в контейнере, стандартная библиотека плюс `sherpa-onnx`; плеер — стандартная библиотека и GTK.
- Docker run/create — с `--label owner=claude-code --name claude-<назначение>`; живые `~/.claude-tts` и порт 8737 не
  трогаются.

**User decisions (already made):**
- TTS сервис — отдельный контейнер рядом с клиентом, «текст → WAV», только Supertonic (карта).
- Голоса — из папки хоста; выбрать из списка, скачать и удалить в настройках плеера (2026-12-19).
- Python 3.15 в контейнерах, образец — `~/Programs/notify` (карта).
- Озвучка в плеере — по прослушиванию: текст скачивается, когда сообщение начинает звучать (К6, 2026-12-19).

---

### Task 1: TTS сервис — синтез и список голосов

**Goal:** контейнер сервиса отдаёт `GET /voices` и синтезирует предложение в WAV.

**Files:**
- Create: `tts/tts_service/{__init__,__main__,config,api,engine,voices}.py`, `tts/tests/`, `tts/Dockerfile`,
  `tts/.dockerignore`, `tts/compose.yaml`, `tts/.env.example`, `tts/systemd/{tts-service.service,tts-service-service}`,
  `tts/tts_service/NOTICE` (MIT форка), `docs/wiki/modules/tts-service.md`
- Modify: `.gitignore` (`tts/.env`)
- Test: `tts/tests/` — tts-unit —
  `docker build --target test -t tts-service:test tts && docker run --rm --label owner=claude-code --name claude-tts-service-unit tts-service:test`

**Wiki:** docs/wiki/modules/tts-service.md (новая страница)

**Contract:** К5 — синтез и список голосов (каталог — Task 2)

```
```
/voices (чтение и запись) ← ${XDG_DATA_HOME:-~/.local/share}/tts/voices supertonic-3/ tts.json, voice.bin, … # папка с
tts.json и voice.bin — голос Supertonic
```

```http
GET  /voices
→ 200 [{"id": "supertonic-3", "speakers": 10, "langs": ["ru", "en", …]}]

POST /synthesize  {"text": "…", "voice": "supertonic-3", "speaker": 3, "speed": 2.0, "lang": "ru"}
→ 200 audio/wav                   # скорость и громкость (−16 dBFS) уже применены
→ 400 нет text, неверный speed или speaker
→ 404 нет такого голоса
→ 413 text длиннее 10 000 символов
→ 500 {"error": "…"}              # движок упал

GET  /voices/catalog              # голоса Supertonic, которые можно скачать
→ 200 [{"id": "sherpa-onnx-supertonic-3-tts-int8-2026-05-11", "bytes": 128774318, "installed": false}]
→ 502 {"error": "…"}              # источник недоступен

POST   /voices/{id}               # скачать из каталога в папку голосов; ответ — когда голос готов
→ 201                             # голос появился в GET /voices
→ 200                             # уже скачан
→ 404 нет в каталоге
→ 502 {"error": "…"}              # скачивание или распаковка не удались; папка голосов не изменилась

DELETE /voices/{id}               # удалить папку голоса
→ 204 | 404 нет такого голоса
```
```

**Acceptance Criteria:**
- [ ] `GET /voices` перечитывает папку на каждый запрос: голос с `tts.json` и `voice.bin` есть, папка без них
      пропущена (строка в stderr); `speakers` и `langs` — из модели
- [ ] `POST /synthesize` с подменённым движком: 200 `audio/wav`; нет `text`, `speed` вне 0.5–4.0, `speaker` вне диапазона →
      400; нет голоса → 404; текст длиннее 10 000 → 413; сбой движка → 500 `{"error"}`
- [ ] модель грузится при первом запросе к голосу и остаётся в памяти (второй запрос не грузит)
- [ ] скорость ≠ 1 проходит через ffmpeg atempo, громкость выравнивается до −16 dBFS (`level.py` форка), как в демоне
- [ ] тест с настоящей моделью (запускается, когда задан путь к голосу): русское предложение даёт WAV длиннее 0,5 с и не
      тишину
- [ ] `serve`: SIGTERM — выход 0; занятый адрес — 1; неверное окружение — 2

**Verify:** `docker build --target test -t tts-service:test tts && docker run --rm --label owner=claude-code --name claude-tts-service-unit tts-service:test` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — по критериям выше; движок подменяется на уровне интерфейса `engine`.
- [ ] **Step 2: Implement** — по устройству `server/`; синтез — перенос `sherpa_speak.py`/`level.py` форка
      (`~/Programs/claude-code-tts/src/claude_code_tts/`), уведомление MIT.
- [ ] **Step 3: Wiki** — новая страница, `docs/tools/wiki.py index`, `check`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 2: Каталог голосов — список, скачать, удалить

**Goal:** сервис показывает голоса Supertonic из выпуска `tts-models` sherpa-onnx, скачивает их в папку голосов и удаляет.

**Files:**
- Create: `tts/tts_service/catalog.py`, `tts/tests/test_catalog.py`
- Modify: `tts/tts_service/api.py`, `tts/tts_service/config.py` (базовый адрес GitHub — переменная окружения для тестов)
- Test: tts-unit — `docker build --target test -t tts-service:test tts && docker run --rm --label owner=claude-code --name claude-tts-service-unit tts-service:test`

**Wiki:** docs/wiki/modules/tts-service.md

**Contract:** К5 — маршруты каталога (`GET /voices/catalog`, `POST /voices/{id}`, `DELETE /voices/{id}`) из артефакта
Task 1.

**Acceptance Criteria:**
- [ ] каталог — ассеты с `supertonic` в имени из ответа API GitHub (заглушка), `id` — имя без `.tar.bz2`, `bytes`,
      `installed` — есть ли такая папка голоса
- [ ] GitHub недоступен или ответил ошибкой → 502 `{"error"}`
- [ ] `POST`: архив скачивается и распаковывается во временную папку рядом, затем переименовывается целиком → 201, голос
      виден в `GET /voices`; уже есть → 200; нет в каталоге → 404
- [ ] обрыв скачивания, битый архив, архив без `tts.json`/`voice.bin`, путь вне папки в архиве → 502, папка голосов не
      изменилась, временные файлы убраны
- [ ] два одновременных `POST` одного голоса не портят папку (второй ждёт или получает 200)
- [ ] `DELETE` удаляет папку голоса → 204; нет → 404; загруженная модель выгружается

**Verify:** `docker build --target test -t tts-service:test tts && docker run --rm --label owner=claude-code --name claude-tts-service-unit tts-service:test` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — заглушка GitHub и раздачи архивов на `http.server` в процессе теста.
- [ ] **Step 2: Implement** — `tarfile` с фильтром `data` стандартной библиотеки.
- [ ] **Step 3: Wiki** — страница сервиса; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 3: Клиент TTS сервиса и подготовка текста в плеере

**Goal:** плеер режет и чистит текст сообщения и синтезирует предложения через сервис.

**Files:**
- Create: `tts_player/tts_client.py`, `tts_player/speech_text.py` (перенос `filter.py` и `split_sentences` форка, MIT),
  `docs/wiki/modules/tts-client.md`
- Test: `tests/test_tts_client.py`, `tests/test_speech_text.py` — player-unit —
  `python3 -m unittest tests.test_tts_client tests.test_speech_text`

**Wiki:** docs/wiki/modules/tts-client.md (новая страница)

**Contract:** читающая сторона К5

```python
def speech_sentences(text: str) -> list[str]      # чистка (filter.py) и деление на предложения, как в демоне

@dataclass(frozen=True)
class Voice:        id: str; speakers: int; langs: list[str]
@dataclass(frozen=True)
class CatalogVoice: id: str; bytes: int; installed: bool
class TtsError(Exception): ...                     # нет связи, тайм-аут, 400/500/502, битый ответ

class TtsClient:
    def __init__(self, url: str, *, timeout: float = 60.0) -> None   # адрес — как у ServerApi (server_address)
    def voices(self) -> list[Voice]
    def synthesize(self, text: str, voice: str, speaker: int, speed: float, lang: str) -> bytes   # WAV
    def catalog(self) -> list[CatalogVoice]
    def install(self, voice_id: str) -> None
    def remove(self, voice_id: str) -> None
```

**Acceptance Criteria:**
- [ ] `speech_sentences` даёт то же деление и чистку, что форк (тесты форка на `filter_text`/`split_sentences`
  переносятся)
- [ ] ответы заглушки разбираются в датаклассы; 404 голоса и прочие ошибки → `TtsError` с причиной
- [ ] адрес с путём или не `http://` → `ValueError` (общий `server_address`)

**Verify:** `python3 -m unittest tests.test_tts_client tests.test_speech_text` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — заглушка на `http.server`; первой строкой — `import tests`.
- [ ] **Step 2: Implement** — перенос правил форка без изменений, уведомление MIT.
- [ ] **Step 3: Wiki** — новая страница, `index`, `check`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 4: Ядро плеера синтезирует через TTS сервис

**Goal:** сообщения и «свой текст» плеера озвучиваются через `TtsClient`; демон claude-tts, его очередь и воркеры
синтеза плееру не нужны.

**Files:**
- Modify: `tts_player/player.py`, `tts_player/queue.py`, `tts_player/text_speaker.py`, `tts_player/settings.py` (или где
  `PlayerSettings`: голос, говорящий, скорость, язык, адрес TTS сервиса), `tts_player/__main__.py`
- Delete (заменены): `tts_player/daemon_queue.py`, `tts_player/daemon_settings.py`, `tts_player/synth_worker.py`,
  `tts_player/sentence_counter.py`, `tts_player/sentence_count_worker.py`, `tts_player/claude_tts_python.py` и их тесты
  — только то, что после правки никто не зовёт
- Test: `tests/test_player.py`, `tests/test_text_speaker.py` и соседние — player-unit —
  `python3 -m unittest discover -s tests`

**Wiki:** docs/wiki/modules/player-core.md, docs/wiki/modules/synthesis-and-storage.md,
docs/wiki/modules/settings-and-runtime.md, docs/wiki/integrations/claude-code-tts.md

**Contract:** читающая сторона К5 в ядре: `TtsClient` и `speech_sentences` из Task 3 (своего артефакта нет).

**Acceptance Criteria:**
- [ ] сообщение озвучивается по предложениям: первое звучит, пока синтезируется второе; подсветка звучащего места
  сохраняется; WAV кладётся в `SentenceStore`
- [ ] голос, говорящий, скорость и язык — из настроек плеера; при первом запуске переносятся из активной персоны
  `~/.claude-tts/config.json`, если он есть; голоса настроек нет в `voices()` — берётся первый доступный, это видно в
  настройках
- [ ] сервис не ответил или ошибся — предложение не звучит, в окне строка ошибки, сообщение не считается прослушанным
- [ ] «свой текст» синтезируется так же, через сервис
- [ ] смена голоса или скорости переозвучивает сообщение при начале проигрывания, как сейчас
- [ ] в коде плеера нет обращений к демону claude-tts и `queue_dir`; удалённые модули никто не импортирует
- [ ] полный `python3 -m unittest discover -s tests` зелёный, кроме известного провала ширины (его чинит Task 5)

**Verify:** `python3 -m unittest discover -s tests` → только известный провал

**Steps:**

- [ ] **Step 1: Failing tests** — ядро с заглушкой `TtsClient` по критериям.
- [ ] **Step 2: Implement** — заменить путь «задача демону → WAV по `/sentence`» на `TtsClient.synthesize` в фоне;
  удалить ставшее мёртвым.
- [ ] **Step 3: Wiki** — страницы из **Wiki**; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 5: Голоса в настройках плеера — выбор, скачать, удалить

**Goal:** экран настроек показывает установленные голоса и каталог; голос выбирается, скачивается и удаляется кнопками.

**Files:**
- Modify: `tts_player/window.py`, `tts_player/view.py`, `tests/gui_window_cases.py`
- Test: `tests/test_view.py`, `tests/test_window_gui.py` — player-unit —
  `python3 -m unittest tests.test_view tests.test_window_gui`

**Wiki:** docs/wiki/modules/window-and-view.md

**Contract:** читающая сторона маршрутов каталога К5 в окне — `TtsClient.catalog/install/remove` из Task 3 (своего
артефакта нет).

**Acceptance Criteria:**
- [ ] выпадающий список голосов из `voices()`, говорящий и язык — из выбранного голоса
- [ ] список каталога с размером; «Скачать» у неустановленного — идёт в фоне, окно не замирает, по готовности голос в
  списке; «Удалить» у установленного — после подтверждения
- [ ] сервис или GitHub недоступны — строка ошибки в окне, остальное работает
- [ ] `test_long_voice_description_does_not_widen_window` проходит (ширина ≤ 420)

**Verify:** `python3 -m unittest tests.test_view tests.test_window_gui` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — случаи окна под broadwayd, как соседние.
- [ ] **Step 2: Implement** — по устройству экрана настроек.
- [ ] **Step 3: Wiki** — страница окна; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 6: Приёмка через стык — клиент против сервиса в compose

**Goal:** `TtsClient` на хосте синтезирует русское предложение настоящим голосом Supertonic сервиса в контейнере.

**Files:**
- Create: `tests/test_tts_joint.py`
- Modify: `docs/wiki/testing/running-tests.md`
- Test: tts-joint — команда из **Test layers**

**Wiki:** docs/wiki/testing/running-tests.md

**Contract:** К5 через стык; своего артефакта у задачи нет.

**Acceptance Criteria:**
- [ ] без `TTS_SERVICE_URL` пропускается
- [ ] `voices()` видит `supertonic-3` из временной папки; `speech_sentences` + `synthesize` дают WAV каждого
  предложения, длиннее 0,5 с, не тишина, громкость около −16 dBFS
- [ ] `speed=2.0` даёт WAV заметно короче, чем `speed=1.0`
- [ ] `catalog()` против настоящего GitHub — при доступной сети, иначе пропуск этой проверки
- [ ] после команды нет контейнера, образа `tts-service:joint` и временной папки

**Verify:** команда tts-joint из **Test layers** → `OK`

**Steps:**

- [ ] **Step 1: Write the joint test**.
- [ ] **Step 2: Run** — команда tts-joint.
- [ ] **Step 3: Wiki** — `running-tests.md`; поднять `verified`.
- [ ] **Step 4: Commit** — файлы задачи, по путям.
