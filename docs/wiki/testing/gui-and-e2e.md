---
type: Testing
title: "GUI-тесты окна и e2e плеера"
description: "Случаи окна под broadwayd, как их запускает test_window_gui, и приёмка процесса плеера в test_player_e2e"
sources:
  - resource: ../../../tests/test_window_gui.py
  - resource: ../../../tests/gui_window_cases.py
  - resource: ../../../tests/test_player_e2e.py
verified: 2026-12-19T15:22:49Z
---

# GUI-тесты окна и e2e плеера

Общие правила запуска и заглушки — на странице [Запуск тестов и общие заглушки](running-tests.md).

## Окно: gui_window_cases.py и test_window_gui.py

`tests/gui_window_cases.py` — случаи окна плеера поверх подменённого контроллера (`FakePlayer`, `FakeTts` — голоса и
каталог сервиса приходят по `answer()` теста, скачивание и удаление идут до `finish_change()`, `FakePrefs`,
`FakeTextSpeaker`, `FakeMediaKeys`). Классы: `PlayerWindowTest`, `SettingsScreenTest`, `TextScreenTest`, `HotkeysTest`,
`TrayMenuTest`, `TrayClickTest`, `MissingMechanismsTest`, `TrayFallbackTest`. Имя не `test_*.py`, поэтому `discover`
модуль не подбирает. Без `GDK_BACKEND=broadway` и без `TTS_PLAYER_GUI_TESTS=1` модуль пропускается (`SkipTest`); с
`TTS_PLAYER_GUI_TESTS=1` случаи идут на настоящем дисплее, только вручную. Значок XApp в случаях не создаётся; запасной
`Gtk.StatusIcon` — только в `TrayFallbackTest`.

`tests/test_window_gui.py` (`WindowGuiTest`) запускает эти случаи:

1. Во временном `XDG_RUNTIME_DIR` (права 0700) поднимает `broadwayd` на `127.0.0.1` со свободным HTTP-портом, дисплей
   `:7`; готовность — строка `Listening on` (ожидание 5 с).
2. Гоняет `python3 -m unittest tests.gui_window_cases -v` в подпроцессе с `GDK_BACKEND=broadway`, `BROADWAY_DISPLAY=:7`,
   без `DISPLAY`, `WAYLAND_DISPLAY` и `TTS_PLAYER_GUI_TESTS` (таймаут 60 с). На экран пользователя ничего не попадает.
3. Требует код возврата 0, `OK` в выводе и отсутствия слова `skipped`.

Без `broadwayd` в `PATH` (пакет `libgtk-3-bin`) тест пропускается.

## e2e плеера: test_player_e2e.py

`PlayerProcessCase` запускает процесс `tts_player` во временном окружении: свои `XDG_RUNTIME_DIR`, `XDG_CONFIG_HOME`,
`HOME` и сессионная шина `FakeBus` (настоящие плееры пользователя на паузу не ставятся). API плеера слушает свободный
порт из `settings.json`; его адрес — `TTS_PLAYER_URL` для клиентов. Синтез — заглушка TTS сервиса `FakeTtsService`
(`http.server` в процессе теста, её адрес — `tts_url` в `settings.json`): по умолчанию держит `POST /synthesize`, и
предложения кладёт тест настоящим `bin/tts-player sink` (`POST /sentence`) с id задачи синтеза из строк журнала плеера
`piece`/`whole`; с `answering` отвечает WAV — синтез идёт по-настоящему через процесс плеера. Сессии и задачи приходят
запросами `POST /session` и `POST /speak`; результат проверяется по строкам stderr плеера. Звук — короткие WAV,
создаваемые `make_wav`.
