---
type: Testing
title: "Запуск тестов и общие заглушки"
description: "Команда запуска, окружение GIO без GVfs, общие заглушки источника серверов и MPRIS, свободный порт"
sources:
  - resource: ../../../tests/__init__.py
  - resource: ../../../tests/test_tests_env.py
  - resource: ../../../tests/fake_feed.py
  - resource: ../../../tests/ports.py
  - resource: ../../../tests/install_scripts.py
  - resource: ../../../tests/mpris_fake.py
  - resource: ../../../tests/server_joint.py
  - resource: ../../../tests/test_sse_joint.py
  - resource: ../../../tests/test_hook_joint.py
  - resource: ../../../tests/test_paging_joint.py
  - resource: ../../../tests/test_feed_joint.py
  - resource: ../../../tests/test_tts_joint.py
verified: 2026-12-19T19:05:51Z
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

- `fake_feed.py` — `FakeFeed`: заглушка [источника серверов](../modules/server-feed.md) для ядра
  (`Player(feed=FakeFeed)`). Запоминает `older`, `forget_older` (`forgotten`), `set_servers`, `stop`, файл курсоров;
  `fetch_text` ждёт `deliver()` теста — ответ текстом из `texts` по (сервер, сессия, номер), нет его — `None`.
  Используют `test_player`, `test_text_speaker`.
- `ports.py` — `free_port()`: порт, который сейчас никто не слушает (сервер «не запущен» или адрес для своего процесса).
  Используют `test_claude_code_hook`, `test_window_gui`.
- `install_scripts.py` — копия клона и заглушки команд для тестов `install.sh` и `uninstall.sh`
  ([install.sh](../install/install-script.md#тесты)).
- `mpris_fake.py` — `FakeBus` (своя шина `Gio.TestDBus` на каждый тест; `address` — для `DBUS_SESSION_BUS_ADDRESS`
  процесса плеера) и `FakePlayer` (MPRIS-плеер `org.mpris.MediaPlayer2.<имя>`: отвечает на `Get(PlaybackStatus)`,
  `Pause`, `Play`, шлёт `PropertiesChanged`, пишет вызовы в `calls`). Режимы: `ANSWER`, `ERROR` (ошибка D-Bus), `SILENT`
  (на `Pause` не отвечает до `answer_pending()`). `vanish()` убирает имя с шины. Используют `test_media_keys`,
  `test_mpris_pause`, `test_player`, `test_player_e2e`.

## Стык с сервером

Общее тестов стыка — `tests/server_joint.py`: адрес `TTS_SERVER_URL`, сторожевой таймер `WATCHDOG` (15 с: ответ сервера
и событие потока), причина пропуска без адреса, `wait_for_server()` (ждать первого ответа поднятого контейнера), запросы
К2 (`send`, `open_session`, `add_message` — номер сообщения, `select_session`, `close_session`),
`delete_session(session_id)` (уборка сессии, сбой уборки не заслоняет сбой теста) и `read_state` (состояние нового
потока: курсор после его блока с одним id и события до него).

`tests/test_sse_joint.py` — `EventStream` на хосте против настоящего сервера в compose: сессия и сообщение по К2
приходят по К3 как `session.opened` и `message.created` — без `text`, текст берёт `ServerApi.message` по номеру из
события; второй поток с курсором первого получает только позднее; состояние нового потока — только `session.opened`
активных сессий, без сообщений и `session.selected`; курсор после состояния (блок с одним id) не возвращает ничего из
сделанного до подключения; курсор чужой эпохи даёт `stream.reset`, затем состояние. Перед случаями тест ждёт, пока
сервер начнёт отвечать (до 15 с). Идентификаторы сессий уникальны на запуск, тест закрывает свои сессии
(`DELETE /sessions/{sid}` — закрытие без стирания; сбой уборки не заслоняет сбой теста). Без `TTS_SERVER_URL` все случаи
пропускаются (`skipped`), поэтому `discover` его не требует.

`tests/test_paging_joint.py` — К6 через `ServerApi`: после 12 сообщений по К2 и `DELETE` сессии нет в `sessions()`, но
`messages()` листает её; `POST /sessions` с тем же id возвращает её в `sessions()` и шлёт живой `session.opened` в поток
(поток открыт до закрытия, курсор — после состояния); страницы идут от новых к старым (10 новейших, затем 2 с `done`),
`message()` отдаёт отправленный текст; неизвестные сессия и сообщение — `None`.

Запуск — отдельно от установленного сервера: свой проект compose (`tts-server-joint`), свой образ (`tts-server:joint`),
порт 18737 вместо 8737 и данные во временном каталоге (`XDG_DATA_HOME`); `CLAUDE_PROJECTS_DIR` нужен хуку. После тестов
контейнер, сеть, образ и каталоги убираются, код выхода — тестов:

```bash
(export COMPOSE_PROJECT_NAME=tts-server-joint TTS_SERVER_IMAGE=tts-server:joint TTS_SERVER_PORT=18737 \
   XDG_DATA_HOME="$(mktemp -d)" CLAUDE_PROJECTS_DIR="$(mktemp -d)"
 (cd server && docker compose up -d --build) \
   && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_sse_joint tests.test_hook_joint \
        tests.test_paging_joint
 status=$?
 (cd server && docker compose down --rmi all)
 rm -rf "$XDG_DATA_HOME" "$CLAUDE_PROJECTS_DIR"
 exit $status)
```

### Стык источника серверов

`tests/test_feed_joint.py` — ядро `Player` с настоящим `ServerFeed` на хосте против сервера в compose. Синтез и деление
текста — заглушки (`StubSynthesizer` вместо `TtsClient`, запоминает предложения; `StubSplitter`), воспроизведение —
`StubPlayback`; главный цикл GLib тест крутит сам (`pump_until`, до 15 с). Сессия и 12 сообщений по К2: в ядре сессия и
новейшая страница сообщений без текста, `older()` приносит остальные (все 12). Проигрывание первого скачивает его текст
с сервера (`fetch_text`) — он уходит в синтез как отправлен. Прослушанное первое (предложение приходит файлом,
`on_finished`) после перезапуска плеера (`shutdown`, новый `Player` в тех же каталогах: курсоры и `messages.json`
прошлого запуска, настройки с сервером стыка — `apply_prefs` до `start`, как в `__main__`) в ядро не возвращается, хотя
сервер отдал его страницей, а текст на сервере остался. `DELETE /sessions/{sid}` убирает сессию из ядра,
`POST /sessions` — возвращает с историей (все 12). Без `TTS_SERVER_URL` пропускается. Запуск — тот же проект compose,
образ и порт, что выше; команда с уборкой контейнера, образа и каталогов:

```bash
(export COMPOSE_PROJECT_NAME=tts-server-joint TTS_SERVER_IMAGE=tts-server:joint TTS_SERVER_PORT=18737 \
   XDG_DATA_HOME="$(mktemp -d)" CLAUDE_PROJECTS_DIR="$(mktemp -d)"
 trap '(cd server && docker compose down --rmi all); rm -rf "$XDG_DATA_HOME" "$CLAUDE_PROJECTS_DIR"' EXIT
 (cd server && docker compose up -d --build) \
   && TTS_SERVER_URL=http://127.0.0.1:18737 python3 -m unittest tests.test_feed_joint)
```

### Стык хука

`tests/test_hook_joint.py` — скрипт [`bin/claude-code-hook`](../integrations/claude-code-hook.md) на хосте → сервер в
compose → `EventStream` на хосте. Скрипт запускается копией во временном каталоге с собственным `.env`
(`TTS_SERVER_URL`), журнал `hook.log` — туда же (`XDG_STATE_HOME`): живой `bin/.env` не нужен. Transcript лежит в
`CLAUDE_PROJECTS_DIR` (временный каталог, compose монтирует его в контейнер по тому же пути `:ro`) и собирается из
образцов `server/tests/fixtures/*.jsonl`. Один ход одной сессии: `start` → `session.opened` (`claude-code`, тот же
`cwd`); `prompt` с введённым текстом (признак — запись запроса в transcript через монтирование) → `session.selected`;
`post-tool-use` после дописанного текста → `intermediate`; `pre-tool-use` AskUserQuestion → `question`; `stop` →
`reply`; `end` → `session.closed`. Событие `message.created` приходит без текста: тест сверяет вид и текст сообщения
через `ServerApi.message`. Хук шлёт в фоне, поэтому тест ждёт событий потока (`Collector`, до 15 с), а не спит, и зовёт
следующий хук после события предыдущего. Без `TTS_SERVER_URL` тест пропускается; без `CLAUDE_PROJECTS_DIR` падает.
Сессию тест закрывает.

## Стык с TTS сервисом

`tests/test_tts_joint.py` — `TtsClient` на хосте против [TTS сервиса](../modules/tts-service.md) в compose с настоящим
голосом Supertonic. Голос — копия папки `joint_voice()` во временной папке (compose монтирует её в `/voices`): живая
папка голосов не трогается. `joint_voice()` берёт `TTS_JOINT_VOICE`, иначе папку с `supertonic-3` в имени, `tts.json` и
`voice.bin` из папки голосов [install.sh client](../install/install-script.md#роль-client)
(`${XDG_DATA_HOME:-~/.local/share}/tts/voices`), иначе `~/.claude-tts/sherpa-models/supertonic-3` прежней установки; id
голоса — имя папки (`JointVoiceTest` проверяет порядок без сервиса). Случаи: `voices()` видит этот голос с языком `ru`;
`speech_sentences` режет два предложения, `synthesize` даёт WAV каждого — длиннее 0,5 с, уровень речи около −16 dBFS (±2
дБ, меряется как в сервисе: средний RMS самой громкой пятой части окон по 50 мс); `speed=2.0` даёт WAV короче
`speed=1.0` (меньше 0,7 от него); `catalog()` против настоящего GitHub — в каталоге есть голос с `supertonic` в id,
`installed` — `bool`; случай пропускается, если `api.github.com` недоступен с хоста или сервис ответил 502 (контейнер
без сети). Перед случаями тест ждёт, пока сервис начнёт отвечать (до 15 с). Без `TTS_SERVICE_URL` все случаи
пропускаются, поэтому `discover` его не требует.

Запуск — отдельно от установленного сервиса: свой проект compose (`tts-service-joint`), свой образ
(`tts-service:joint`), порт 18738 вместо 8738 и временная папка голосов (`TTS_VOICES_DIR`). После тестов контейнер,
сеть, образ и папка убираются (`trap … EXIT` — и после Ctrl-C между `up` и `down`), код выхода — тестов. Правило метки
`owner=claude-code` относится к `docker run`/`create`; контейнеры compose опознаются по изолированному проекту
`tts-service-joint`:

```bash
(export COMPOSE_PROJECT_NAME=tts-service-joint TTS_SERVICE_IMAGE=tts-service:joint TTS_SERVICE_PORT=18738 \
   TTS_VOICES_DIR="$(mktemp -d)"
 trap '(cd tts && docker compose down --rmi all); rm -rf "$TTS_VOICES_DIR"' EXIT
 cp -r "$(python3 -c 'from tests.test_tts_joint import joint_voice; print(joint_voice())')" "$TTS_VOICES_DIR/"
 (cd tts && docker compose up -d --build) \
   && TTS_SERVICE_URL=http://127.0.0.1:18738 python3 -m unittest tests.test_tts_joint)
```

Тесты окна и e2e плеера — на странице [GUI-тесты окна и e2e](gui-and-e2e.md).
