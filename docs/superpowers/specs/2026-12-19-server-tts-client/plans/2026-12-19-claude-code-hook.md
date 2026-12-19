# Хук Claude Code → сервер (К1) — план реализации

**Status:** accepted

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers-extended-cc:subagent-driven-development (recommended) or superpowers-extended-cc:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** события хуков Claude Code уходят из `bin/claude-code-hook` в сервер, не держа чат, а сервер сам разбирает их
(ответ, промежуточный текст, вопрос, выбор сессии) и пишет в хранилище; `install.sh server` ставит сервер и хуки.

**Architecture:** сервер принимает `POST /claude-code/{event}`, сначала пишет JSON хука во входящую таблицу sqlite и
отвечает 202; фоновый разборщик берёт записи по порядку прихода, по одной на сессию, и переводит их в операции `Store`
(К2 уже есть). Разбор transcript и выбор сессии переносятся из форка claude-code-tts (`cli.py`, `_speak_from_hook`) и
`tts_player/hook_command.py` (`is_typed`, `questions_text`) в пакет `tts_server`; последовательный разбор снимает
блокировки и «двойники» форка, но не правила «не повторять». Скрипт хука — bash с `curl` в фоне.

**Tech Stack:** Python 3.15, только стандартная библиотека (сервер); bash и curl (хук); Docker Compose. Новых
зависимостей нет.

**Test layers:** server-unit — приём, входящая таблица, разборщик и разбор transcript в процессе —
`docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`;
player-unit — скрипт хука против заглушки сервера и `install.sh server` с заглушками `docker`/`systemctl` —
`python3 -m unittest tests.test_claude_code_hook tests.test_install_server tests.test_claude_settings`; hook-joint —
скрипт хука на хосте → сервер в compose → поток К3 —
`(export COMPOSE_PROJECT_NAME=tts-server-joint TTS_SERVER_IMAGE=tts-server:joint TTS_SERVER_PORT=18737 XDG_DATA_HOME="$(mktemp -d)" CLAUDE_PROJECTS_DIR="$(mktemp -d)"; (cd server && docker compose up -d --build) && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_hook_joint; status=$?; (cd server && docker compose down --rmi all); rm -rf "$XDG_DATA_HOME" "$CLAUDE_PROJECTS_DIR"; exit $status)`.

**Slice:** К1. Хук Claude Code → сервер — переводит события хука в операции хранилища, которое заложили К2 и К3; разбор
transcript переносится из форка; переключение хуков в `install.sh server`.

**Next slices (not planned here), in build order:**
1. К5. Клиент → TTS сервис: синтез — последний: клиент озвучивает сообщения, которые уже приходят по К3 от настоящих
   хуков; каталог голосов, `install.sh client`, удаление старого кода плеера.

**Spec:** docs/superpowers/specs/2026-12-19-server-tts-client/design.md

**Assumptions:**
- Поля JSON хуков Claude Code (`session_id`, `cwd`, `transcript_path`, `last_assistant_message`, `prompt`, `tool_name`,
  `tool_input`, `tool_use_id`) — как их читает работающий `tts_player/hook_command.py` и форк; поле
  `last_assistant_message` проверено по документации Claude Code (карта, Н63–Н66) — не рискованно.
- Transcript дописывается после хука (Stop с 2.1.286 — позже хука) — форк это уже обходит (запись «ответ сказан»,
  пропуск при появлении строки); правило переносится, проверяется тестами Task 2.
- Каталог `~/.claude/projects` монтируется в контейнер по тому же абсолютному пути только на чтение — Docker это умеет;
  проверяется тестом стыка Task 5.
- `curl --retry 3 --retry-connrefused` есть в curl 7.52+ — на машине curl 8.x — не рискованно.
- Известный исходный провал `test_long_voice_description_does_not_widen_window` чинится в срезе клиента (карта).
- Порт 8737 — живой плеер; всё в ветке проверяется на 18737 и во временных каталогах; живой `~/.claude/settings.json` не
  трогается (тест `install.sh server` — во временном `HOME`).

## Global Constraints

- Хук всегда выходит с 0 и сразу: запрос уходит в фоне, до трёх повторов; сбой после повторов — строка в
  `${XDG_STATE_HOME:-~/.local/state}/tts/hook.log`.
- Адрес сервера для хука — `TTS_SERVER_URL` из `.env` рядом с настоящим файлом скрипта (`bin/.env`, в git не идёт),
  иначе `http://127.0.0.1:8737`.
- `POST /claude-code/{event}`: 202 — только после записи JSON в sqlite; 400 — неизвестное событие или не JSON-объект.
- Разбор — по порядку прихода, по одной записи на сессию; после перезапуска сервера продолжается с неразобранных.
- harness сессий Claude Code — `claude-code`; события и поля — `{entity}.{action}`, `session_id`.
- Место, до которого прочитан transcript, хранится в sqlite.
- Python 3.15 и только стандартная библиотека в `server/`.

**User decisions (already made):**
- Хук не держит чат: запрос в фоне, до трёх повторов, скрипт выходит сразу (2026-12-19).
- Хук не достучался до сервера — событие теряется, строка в журнале хука (карта).
- Промежуточная речь нужна; выбор сессии по вводу (⏩) остаётся (карта).
- `install.sh` — по ролям аргументом: `server` — контейнер сервера, сервис systemd, хуки Claude Code и плагин OpenCode
  (карта).
- Сообщение в незнакомую сессию на практике не приходит — без дописывания папки (2026-12-19).

---

### Task 1: Приём хуков, входящая таблица и разборщик — start, end, prompt, stop

**Goal:** сервер принимает события хука, хранит их до разбора и переводит `start`, `end`, `prompt`, `stop` в операции
хранилища.

**Files:**
- Create: `server/tts_server/claude_code.py` (разбор событий), `server/tts_server/inbox.py` (входящая таблица и
  разборщик)
- Modify: `server/tts_server/api.py` (маршрут), `server/tts_server/__main__.py` (запуск и остановка разборщика),
  `server/tts_server/store.py` (если входящая таблица живёт в той же базе — схема)
- Test: `server/tests/test_claude_code.py`, `server/tests/test_inbox.py` — server-unit —
  `docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`

**Wiki:** docs/wiki/modules/server.md

**Contract:** К1 — сторона сервера

```http
POST /claude-code/{event}      body: JSON хука
→ 202  принято, разбор в фоне
→ 400  неизвестное событие или JSON не разобран
```

| event                            | событие сервера                                                  | откуда текст                                                |
|----------------------------------|------------------------------------------------------------------|-------------------------------------------------------------|
| `start`                          | `session.opened` (session_id, cwd, harness `claude-code`)        | —                                                           |
| `end`                            | `session.closed` (сессия и её сообщения убраны)                  | —                                                           |
| `prompt`                         | `session.selected` — только если текст ввёл человек (`is_typed`) | —                                                           |
| `stop`                           | `message.created`, kind `reply`                                  | `last_assistant_message`                                    |
| `post-tool-use`                  | `message.created`, kind `intermediate`                           | transcript после последнего прочитанного места              |
| `pre-tool-use` (AskUserQuestion) | `message.created`, kind `question`                               | промежуточный текст из transcript и вопросы из `tool_input` |

(В этой задаче — первые четыре строки; `post-tool-use`, `pre-tool-use` и разбор transcript — Task 2: до неё запись этих
событий принимается и помечается разобранной без событий.)

**Acceptance Criteria:**
- [ ] `POST /claude-code/start` с `{"session_id","cwd"}` → 202, затем в журнале `session.opened` с этим `cwd` и harness
  `claude-code`
- [ ] `end` → `session.closed`; `stop` с `last_assistant_message` → `message.created` kind `reply` с этим текстом;
  пустой или из одних пробелов текст — без события
- [ ] `prompt` с текстом, который ввёл человек, → `session.selected`; системные вставки (как в `is_typed` и
  `transcript_prompt_kind` `tts_player/hook_command.py`) — без события; правило и его тесты переносятся без изменений
- [ ] неизвестное событие и тело не JSON-объект → 400, во входящей таблице ничего не появилось
- [ ] ответ 202 приходит только после записи в sqlite: сервер, убитый сразу после 202 и поднятый снова, разбирает запись
- [ ] записи одной сессии разбираются в порядке прихода; запись, на которой разбор упал, помечается и не повторяется
  бесконечно (строка в stderr), следующие идут дальше
- [ ] остановка сервера (SIGTERM) не теряет принятые, но не разобранные записи

**Verify:**
`docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`
→ `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — по критериям выше; сервер в процессе теста, ожидание разбора — по событиям хранилища,
  не `sleep`.
- [ ] **Step 2: Implement** — против контракта выше; `is_typed` и его разбор transcript переносятся из
  `tts_player/hook_command.py` в сервер (файл плеера не меняется — его убирает срез клиента).
- [ ] **Step 3: Wiki** — `docs/wiki/modules/server.md`: приём хуков, входящая таблица, разборщик; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 2: Разбор transcript — промежуточный текст, вопрос, ответ без повторов

**Goal:** `post-tool-use` и `pre-tool-use` (AskUserQuestion) дают промежуточный текст и вопрос из transcript, а ответ
Stop и промежуточный текст не звучат дважды.

**Files:**
- Create: `server/tts_server/transcript.py` (чтение transcript, место прочитанного), `server/tests/fixtures/` (образцы
  transcript), `NOTICE` или шапка модуля — уведомление об авторстве форка (MIT)
- Modify: `server/tts_server/claude_code.py`
- Test: `server/tests/test_transcript.py`, `server/tests/test_claude_code.py` — server-unit —
  `docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`

**Wiki:** docs/wiki/modules/server.md

**Contract:** внутренний интерфейс разбора, его зовёт разборщик Task 1

```python
class TranscriptReader:
    def __init__(self, store_db: sqlite3.Connection) -> None     # место прочитанного — в таблице этой базы
    def new_text(self, session_id: str, transcript_path: str) -> str
        # текст ассистента после места прочитанного, кроме уже сказанного ответа Stop; место сдвигается
    def note_reply(self, session_id: str, transcript_path: str, prompt_id: str | None, text: str) -> bool
        # False — этот ответ уже записан (повтор Stop того же хода); True — записан впервые
```

Источник правил — форк `~/Programs/claude-code-tts/src/claude_code_tts/cli.py`: `_speak_from_hook_unguarded` (строки
~2487–2817), `_message_key`, `_first_prompt_line`, `_covered_reply`, `_scan_transcript`, `_extract_assistant_text`;
`questions_text` и `wait_for_tool_use` — `tts_player/hook_command.py`. Блокировки, файлы `.pending` и «двойники»
процессов не переносятся: разбор и так последовательный; правила «что уже сказано» переносятся.

**Acceptance Criteria:**
- [ ] `post-tool-use`: текст ассистента, появившийся в transcript после прошлого разбора, → `message.created`
  `intermediate`; повторный `post-tool-use` без нового текста — без события
- [ ] `pre-tool-use` с `tool_name` `AskUserQuestion` → `message.created` `question`: промежуточный текст и вопросы из
  `tool_input` (как `questions_text`); строка `tool_use` ещё не записана в transcript — разбор ждёт её до 10 с, как
  `wait_for_tool_use`; другие `pre-tool-use` — без события
- [ ] ответ, записанный по Stop из `last_assistant_message`, не приходит второй раз, когда его строка появляется в
  transcript и следующий `post-tool-use`/`stop` читает её
- [ ] два Stop одного хода (один `prompt_id`) дают одно `message.created`
- [ ] финальное сообщение из нескольких текстовых блоков: блоки до последнего приходят, последний — один раз
- [ ] `post-tool-use` с `tool_name` `AskUserQuestion` (ответ человека на вопрос) → `session.selected`, как в
  `voiced_event` `tts_player/hook_command.py`
- [ ] Stop без `last_assistant_message` берёт ответ из transcript
- [ ] файла transcript нет или он не читается — промежуточный текст пропускается со строкой в stderr, без события
- [ ] после перезапуска сервера (та же база) прочитанное не повторяется и непрочитанное не теряется
- [ ] уведомление об авторстве форка (MIT) лежит в коде или `NOTICE`

**Verify:**
`docker build --target test -t tts-server:test server && docker run --rm --label owner=claude-code --name claude-tts-server-unit tts-server:test`
→ `OK`

**Steps:**

- [ ] **Step 1: Fixtures** — образцы transcript JSONL в `server/tests/fixtures/` по форме, которую читает форк (тесты
  форка `~/Programs/claude-code-tts/tests/` — источник образцов).
- [ ] **Step 2: Failing tests** — по критериям выше.
- [ ] **Step 3: Implement** — против интерфейса выше, правила форка без блокировок.
- [ ] **Step 4: Wiki** — `docs/wiki/modules/server.md`: разбор transcript и правила повторов; поднять `verified`.
- [ ] **Step 5: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 6: Commit** — файлы задачи, по путям.

### Task 3: Скрипт хука `bin/claude-code-hook`

**Goal:** скрипт отдаёт JSON хука серверу в фоне с повторами и сразу выходит с 0.

**Files:**
- Create: `bin/claude-code-hook`, `docs/wiki/integrations/claude-code-hook.md`
- Modify: `.gitignore` (`bin/.env`)
- Test: `tests/test_claude_code_hook.py` — player-unit — `python3 -m unittest tests.test_claude_code_hook`

**Wiki:** docs/wiki/integrations/claude-code-hook.md (новая страница)

**Contract:** К1 — сторона хука

```bash
# bin/claude-code-hook <event>
#   event: start | end | prompt | stop | pre-tool-use | post-tool-use
#   stdin: JSON хука Claude Code как есть
#   адрес: TTS_SERVER_URL из .env рядом с настоящим файлом скрипта, иначе http://127.0.0.1:8737
# curl уходит в фон отдельным процессом (stdin хука прочитан заранее), скрипт выходит сразу с 0:
curl -sS --max-time 2 --retry 3 --retry-connrefused -X POST "$TTS_SERVER_URL/claude-code/$1" \
     -H 'Content-Type: application/json' --data-binary @"$body"
# сбой после повторов — строка в ${XDG_STATE_HOME:-~/.local/state}/tts/hook.log
```

**Acceptance Criteria:**
- [ ] при запущенной заглушке сервера тело запроса на `/claude-code/<event>` побайтно равно stdin скрипта
- [ ] скрипт выходит с 0 меньше чем за 0,5 с, когда сервер не отвечает (заглушка держит соединение) и когда порт закрыт
- [ ] сервер, поднятый через 1 с после вызова, всё же получает запрос (повторы)
- [ ] сервер так и не поднялся — в `hook.log` строка с событием и причиной; временный файл тела удалён
- [ ] `bin/.env` с `TTS_SERVER_URL` меняет адрес; скрипт, вызванный через симлинк, читает `.env` рядом с настоящим
  файлом
- [ ] фоновый `curl` не держит stdout/stderr хука открытыми (Claude Code не ждёт его)
- [ ] без аргумента или с неизвестным событием — строка в `hook.log`, выход 0, запроса нет

**Verify:** `python3 -m unittest tests.test_claude_code_hook` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — заглушка сервера на `http.server` в процессе теста, `XDG_STATE_HOME` — временный
  каталог; первой строкой модуля — `import tests`.
- [ ] **Step 2: Implement** — по образцу скрипта `notify` (`~/Programs/notify`): `.env` рядом с `readlink -f` скрипта.
- [ ] **Step 3: Wiki** — новая страница, затем `docs/tools/wiki.py index` и `docs/tools/wiki.py check`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 4: `install.sh server` и `uninstall.sh server`

**Goal:** роль `server` ставит контейнер сервера, сервис systemd, хуки Claude Code на `bin/claude-code-hook` и плагин
OpenCode; transcript Claude Code виден серверу.

**Files:**
- Modify: `install.sh`, `uninstall.sh`, `tts_player/claude_settings.py` (команда хука — параметр, события — те же
  шесть), `server/compose.yaml` (том `${CLAUDE_PROJECTS_DIR:-${HOME}/.claude/projects}` по тому же пути, `:ro`),
  `server/.env.example`
- Test: `tests/test_install_server.py`, `tests/test_claude_settings.py` — player-unit —
  `python3 -m unittest tests.test_install_server tests.test_claude_settings`

**Wiki:** docs/wiki/install/install-script.md, docs/wiki/install/uninstall-script.md,
docs/wiki/integrations/claude-code-hooks.md, docs/wiki/modules/server.md

**Contract:** К1 — установка хуков; своего артефакта у задачи нет, кроме командной строки ролей:

```bash
./install.sh server            # сервер: server/.env из примера (если нет), ссылка и сервис systemd tts-server,
                               # хуки ~/.claude/settings.json → bin/claude-code-hook <event>, плагин OpenCode
./install.sh                   # как раньше (роль клиента — срез К5)
./uninstall.sh server          # сервис остановлен и снят, хуки claude-code-hook убраны из settings.json
```

**Acceptance Criteria:**
- [ ] `install.sh server` во временном `HOME` с заглушками `docker`, `systemctl` на `PATH` пишет в `settings.json` шесть
  хуков на `bin/claude-code-hook <event>` и не оставляет хуков `tts-player-hook`; чужие хуки и настройки остаются
- [ ] повторный `install.sh server` не дублирует хуки
- [ ] заглушки записали `systemctl --user link …/tts-server.service` и `enable --now tts-server.service`
- [ ] `server/.env` создаётся из примера, только если его нет
- [ ] `uninstall.sh server` убирает хуки `claude-code-hook` и отключает сервис; чужие хуки остаются
- [ ] `docker compose config` в `server/` показывает том transcript по тому же абсолютному пути с `:ro`
- [ ] `./install.sh` без роли ведёт себя как раньше (существующие тесты `claude_settings` проходят)

**Verify:** `python3 -m unittest tests.test_install_server tests.test_claude_settings` → `OK`

**Steps:**

- [ ] **Step 1: Failing tests** — по критериям; `install.sh` запускается подпроцессом во временном `HOME`, сеть и
  системные пакеты не трогаются (роль `server` не ставит apt/brew-пакеты плеера).
- [ ] **Step 2: Implement** — разбор роли аргументом; запись хуков — `tts_player.claude_settings` с командой хука
  параметром; плагин OpenCode — как его ставит нынешний `install.sh` (если не ставит — по README плагина).
- [ ] **Step 3: Wiki** — страницы из **Wiki**; поднять `verified`.
- [ ] **Step 4: Verify** — команда выше, вывод в отчёт.
- [ ] **Step 5: Commit** — файлы задачи, по путям.

### Task 5: Приёмка через стык — хук → сервер в compose → поток К3

**Goal:** вызовы `bin/claude-code-hook` на хосте с образцом transcript дают ожидаемые события в потоке сервера.

**Files:**
- Create: `tests/test_hook_joint.py`
- Modify: `docs/wiki/testing/running-tests.md`
- Test: `tests/test_hook_joint.py` — hook-joint — команда из **Test layers**

**Wiki:** docs/wiki/testing/running-tests.md

**Contract:** К1 через стык; своего артефакта у задачи нет — она проверяет артефакт К1 скриптом Task 3 и сервером Tasks
1–2.

**Acceptance Criteria:**
- [ ] без `TTS_SERVER_URL` тест пропускается
- [ ] `start` → `session.opened` (harness `claude-code`, тот `cwd`); `prompt` с введённым текстом → `session.selected`;
  `post-tool-use` после дописанного в transcript текста → `intermediate`; `pre-tool-use` AskUserQuestion → `question`;
  `stop` → `reply`; `end` → `session.closed` — всё через `EventStream` (`tts_player/sse_client.py`)
- [ ] transcript лежит во временном каталоге `CLAUDE_PROJECTS_DIR`, смонтированном в контейнер по тому же пути
- [ ] тест убирает свои сессии

**Verify:** команда hook-joint из **Test layers** → `OK`

**Steps:**

- [ ] **Step 1: Write the joint test** — `TTS_SERVER_URL` для скрипта — через `bin/.env` во временной копии или
  окружение, которое скрипт уважает; живой `bin/.env` не создавать.
- [ ] **Step 2: Run** — команда hook-joint; после неё нет контейнеров, образа `tts-server:joint` и временных каталогов.
- [ ] **Step 3: Wiki** — `docs/wiki/testing/running-tests.md`: тест стыка хука; поднять `verified`.
- [ ] **Step 4: Commit** — файлы задачи, по путям.
