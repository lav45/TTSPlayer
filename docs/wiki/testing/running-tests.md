---
type: Testing
title: "Запуск тестов и общие заглушки"
description: "Команда запуска, окружение GIO без GVfs, общие заглушки API плеера и MPRIS"
sources:
  - resource: ../../../tests/__init__.py
  - resource: ../../../tests/test_tests_env.py
  - resource: ../../../tests/fake_player_api.py
  - resource: ../../../tests/mpris_fake.py
verified: 2026-12-18T23:58:29Z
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

- `fake_player_api.py` — `FakePlayerApi`: настоящий `ApiServer` над настоящим списком сессий (`Sessions` во временном
  файле) и `SentenceStore` во временном каталоге. Задачи, предложения и вызовы плеера (`add`, `remove`, `clear`,
  `select`) запоминаются; вызовы идут прямо в потоке сервера, без цикла GLib. `start()` слушает порт, `stop()`
  останавливает, `free_port()` даёт порт, который никто не слушает (для «плеер не запущен»). Используют тесты клиентов
  API: `test_daemon_interception`, `test_player_hook`, `test_session_command`, `test_sink_command`, `test_player_e2e`
  (только `free_port`).
- `mpris_fake.py` — `FakeBus` (своя шина `Gio.TestDBus` на каждый тест; `address` — для `DBUS_SESSION_BUS_ADDRESS`
  процесса плеера) и `FakePlayer` (MPRIS-плеер `org.mpris.MediaPlayer2.<имя>`: отвечает на `Get(PlaybackStatus)`,
  `Pause`, `Play`, шлёт `PropertiesChanged`, пишет вызовы в `calls`). Режимы: `ANSWER`, `ERROR` (ошибка D-Bus), `SILENT`
  (на `Pause` не отвечает до `answer_pending()`). `vanish()` убирает имя с шины. Используют `test_media_keys`,
  `test_mpris_pause`, `test_player`, `test_player_e2e`.

Тесты окна и e2e плеера — на странице [GUI-тесты окна и e2e](gui-and-e2e.md).
