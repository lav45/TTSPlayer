---
type: Testing
title: "GUI-тесты окна и e2e плеера"
description: "Случаи окна под broadwayd, как их запускает test_window_gui, и приёмка процесса плеера в test_player_e2e"
sources:
  - resource: ../../../tests/test_window_gui.py
  - resource: ../../../tests/gui_window_cases.py
  - resource: ../../../tests/test_player_e2e.py
  - resource: ../../../tests/test_media_keys_e2e.py
verified: 2026-12-31T22:45:38Z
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
`Gtk.StatusIcon` — только в `TrayFallbackTest`. `SettingsScreenTest` проверяет и экран настроек: список серверов
(добавить, неверный адрес — красная строка, убрать любой, «Сохранить» зовёт `apply_prefs`), четыре поля хранения и
ширину экрана не больше 420. `PlayerWindowTest` проверяет и колонку справа от списка (`track_bar`: ▲, точки, ▼; в
строках папок стрелок нет): стрелки недоступны, пока вся сессия помещается в окно, и без открытой папки; ▲ при очереди,
урезанной до хвоста, и страницах назад на сервере доступна и зовёт `older`; точки — `shown_bar.dots`.

`tests/test_window_gui.py` (`WindowGuiTest`) запускает эти случаи:

1. Во временном `XDG_RUNTIME_DIR` (права 0700) поднимает `broadwayd` на `127.0.0.1` со свободным HTTP-портом, дисплей
   `:7`; готовность — строка `Listening on` (ожидание 5 с).
2. Гоняет `python3 -m unittest tests.gui_window_cases -v` в подпроцессе с `GDK_BACKEND=broadway`, `BROADWAY_DISPLAY=:7`,
   без `DISPLAY`, `WAYLAND_DISPLAY` и `TTS_PLAYER_GUI_TESTS` (таймаут 60 с). На экран пользователя ничего не попадает.
3. Требует код возврата 0, `OK` в выводе и отсутствия слова `skipped`.

Без `broadwayd` в `PATH` (пакет `libgtk-3-bin`) тест пропускается. Окружение и запуск дисплея — функции `broadway_env` и
`start_broadwayd` модуля, их же берёт e2e кнопки гарнитуры.

## Кнопка гарнитуры: test_media_keys_e2e.py

`HeadsetButtonTest` — `PlayerProcessCase` с окном: процесс `tts_player --tray` на дисплее broadwayd в своём
`XDG_RUNTIME_DIR`, на его шине — поддельный csd-media-keys (`FakeDaemon` из `test_media_keys.py`, в своём потоке с
циклом GLib), предложения по 2 с. Демон шлёт `MediaPlayerKeyPressed`, результат — по строкам журнала плеера. Случаи:
`Play` ставит звучащее на паузу и снова пускает; новое сообщение на паузе от `Pause` её не снимает; после конца очереди
кнопки отпущены, на следующем ответе захвачены снова и работают.

## e2e плеера: test_player_e2e.py

`PlayerProcessCase` запускает процесс `tts_player --no-gui` во временном окружении: свои `XDG_RUNTIME_DIR`,
`XDG_STATE_HOME` (`self.state`: сессии, сообщения, курсоры), `XDG_CACHE_HOME` (`self.store`: озвучка),
`XDG_CONFIG_HOME`, `HOME` и сессионная шина `FakeBus` (настоящие плееры пользователя на паузу не ставятся). Данные
плееру отдаёт `FakeMessageServer` — заглушка сервера сообщений на `http.server` в процессе теста, её адрес — `servers` в
`settings.json`: открытые сессии (`GET /sessions`), поток К3 (`GET /events`: без `Last-Event-ID` — состояние и блок с
одним id, с ним — события после него, дальше новые по мере появления, `: ping`), страницы и сообщение с текстом К6.
Номер сообщения — номер его события, как у сервера. Тест управляет ею: `open`, `close`, `select`, `say` (сообщение с
текстом). Синтез — заглушка TTS сервиса `FakeTtsService` (`tts_url`): отвечает WAV длиной `seconds`, на `BROKEN` —
заголовок WAV и мусор, с `answering` False держит запрос. `start_player` ждёт подключения плеера к потоку,
`start_listening` — ещё и открытия сессии с её пустой первой страницей: новые сообщения приходят событиями. Результат
проверяется по строкам stderr плеера (`session add`, `message`, `listed`, `piece`, `playing`, `error`, `ended`); при
провале в сообщении — хвост журнала плеера. Случаи: порядок звучания и текст по номеру, битый WAV, прослушанное после
перезагрузки возвращается страницей прослушанным — в списке, но не играет (новый `XDG_RUNTIME_DIR`, курсор и
прослушанное — из постоянной папки), недослушанное восстанавливается и само не играет, недоговорённое синтезом отдаётся
снова, отказ вывода, настройки из файла, пауза других плееров, сигналы выхода, единственный экземпляр, события сессий в
`sessions.json`, курсор вместо повторного `GET /sessions`, закрытие сессии удаляет её файлы, отложенное закрытой папки в
синтез не уходит.
