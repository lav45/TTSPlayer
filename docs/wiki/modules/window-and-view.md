---
type: Module
title: "Окно, представление и запуск"
description: "PlayerWindow и трей на GTK, view без Gtk, __main__ с разбором аргументов и главным циклом."
sources:
  - resource: ../../../tts_player/window.py
  - resource: ../../../tts_player/view.py
  - resource: ../../../tts_player/__main__.py
verified: 2026-12-19T14:53:11Z
---

# Окно, представление и запуск

## Запуск

`__main__.py` разбирает аргументы (`--audio-sink`, `--tts-config-dir`, `--settings-file`, `--no-gui`, `--show`,
`--tray`, `--foreground`) и собирает процесс. `session ...` в первом аргументе уходит в
[session_command](player-api.md).

Порядок: каталог состояния ([runtime_dir](settings-and-runtime.md)); запуск из терминала без `--foreground` — в фон
([Background](settings-and-runtime.md)); единственный экземпляр (`Instance`); проверка графической сессии (без неё выход
1, если нет `--no-gui`). Затем настройки: первый запуск переносит голос персоны claude-tts (`import_voice`, каталог —
`--tts-config-dir`), из них — `TtsClient` по `tts_url` и [Synthesizer](synthesis-and-storage.md); общие на процесс
`OutputIdle`, `DictationGate`, `DictationWatch` (только Linux с `pactl`), `Player` с `Synthesizer`, `SentenceSplitter`,
`Sessions`; настройки применяются до `start()`, API слушает адрес из настроек. С окном создаются `TextSpeaker` (тот же
`Synthesizer`), `PlayerWindow` (тот же `TtsClient`), `TrayIcon` и `MediaKeys` (главный цикл `Gtk.main`); с `--no-gui` —
`GLib.MainLoop`.

`run` ставит выход по SIGTERM, SIGINT и SIGHUP; при выходе сначала `TextSpeaker.shutdown`, затем `Player.shutdown`
(сообщения сохраняются). Нет сессионной шины D-Bus — плеер работает без паузы других плееров и без медиакнопок.

## Представление

`view.py` — модель отображения без Gtk: из `PlayerState` и `TextState` ([TextSpeaker](synthesis-and-storage.md)) строит
то, что показывает окно. `SessionRow` — заголовок папки сессии, `MessageRow` — дорожка (первые `TITLE_WORDS` слов
текста, время прихода задачи, длительность). `tree_rows` — папки по порядку списка, дорожки сразу за заголовком
открытой. `drop_gap`, `dragged_rows`, `gap_row` считают перетаскивание папки. Подписи и доступность кнопок:
`play_pause_label`, `play_pause_enabled`, `stop_enabled`, `text_play_pause_label`, `text_play_enabled`,
`position_label`.

## Окно

`PlayerWindow` (`window.py`) — три экрана в `Gtk.Stack`:

- `main` — служебные значки («Настройки», «Озвучить свой текст»), дерево сессий, ползунок позиции (`SeekSlider`), строка
  сбоя синтеза (`PlayerState.error`, пока она есть), время, ⏹, play/pause и ⏩. Клик по закрытой папке открывает сессию,
  по открытой — закрывает; папку перетаскивают за заголовок; ссылка «[ удалить ]» после подтверждения вызывает
  `Player.remove_session`.
- `settings` — голос, скорость, хвост очереди, пауза других плееров и её тишина (показаны, только если есть MPRIS),
  адрес и порт API. Голоса — `TtsClient.voices` в фоновом потоке при каждом входе (до ответа — голос настроек; ответ
  прежнего входа и после уничтожения окна не показывается); голоса настроек нет — выбран тот, которым звучит синтез
  (`pick_voice`), и строка об этом; сбой — строка причины. «Сохранить» пишет [PlayerSettings](settings-and-runtime.md)
  (говорящий, язык и `tts_url` — из файла как есть), применяет к плееру и остаётся на экране, итог показан внизу.
- `text` — «Озвучка текста»: поле ввода, ползунок, ошибка, play/pause, мусорка «Очистить»; звучащее предложение
  подсвечено. Вход на экран — как переход в другую сессию: главный плеер на паузе и сам не начинает.

Пробел и медиакнопка Play — play/pause видимого экрана, Pause — только пауза; пробел не перехватывается в поле ввода и
на настройках. Медиакнопки ([MediaKeys](playback.md)) захвачены, пока озвучка звучит или на паузе. Окно обновляется по
`on_change` плеера и TextSpeaker и таймером `REFRESH_MS`, пока видно. Закрытие прячет окно в трей.

`TrayIcon` — `XApp.StatusIcon` (при наличии библиотеки) или `Gtk.StatusIcon`; левый клик поднимает окно, правый
открывает меню «Выход».
