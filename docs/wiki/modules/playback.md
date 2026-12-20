---
type: Module
title: "Воспроизведение, пауза других плееров, медиакнопки"
description: "Playback на GStreamer, простой вывода, MPRIS-пауза и захват медиакнопок."
sources:
  - resource: ../../../tts_player/playback.py
  - resource: ../../../tts_player/output_idle.py
  - resource: ../../../tts_player/mpris_pause.py
  - resource: ../../../tts_player/media_keys.py
verified: 2026-12-19T00:00:01Z
---

# Воспроизведение, пауза других плееров, медиакнопки

## Playback

`Playback` (`playback.py`) играет один WAV через GStreamer `playbin`. `play(path, start_s)`, `position()`, `stop()`.
Колбэки: `on_started` (конвейер дошёл до PLAYING, один раз на `play`), `on_finished(path)`,
`on_error(path, text, output_failed)`. `output_failed=True` — `Gst.ResourceError` от sink: недоступен вывод звука, файл
ни при чём; остальное — ошибка файла. Своими Playback пользуются [Player](player-core.md) и
[TextSpeaker](synthesis-and-storage.md).

## OutputIdle

`OutputIdle` (`output_idle.py`) — один на процесс простой вывода: `begin` и `end` отмечают начало и конец звука,
`asleep` — молчит дольше `SUSPEND_AFTER_S` (5 с) или не звучал ни разу. Playback при спящем выводе пускает перед файлом
`WAKE_SILENCE_S` тишины тем же sink: проснувшийся Bluetooth-sink иначе теряет начало звука. Во время тишины `position()`
равна `start_s`.

## MprisPause

`MprisPause` (`mpris_pause.py`) через D-Bus MPRIS ставит на паузу играющие чужие плееры (`pause_playing`), запоминает
прошедших и продолжает их (`resume`). Запомненный плеер, сменивший статус не на Paused или ушедший с шины, забывается.
`forget` забывает без `Play()`, `holding` — есть ли удерживаемые, `stop` отписывается от сигналов. Вызовы асинхронные с
таймаутом `CALL_TIMEOUT_MS`; ошибки — предупреждение в лог. Когда звать, решает [Player](player-core.md).

## MediaKeys

`MediaKeys` (`media_keys.py`) захватывает медиакнопки у демона настроек рабочего стола
(`org.gnome.SettingsDaemon.MediaKeys`: Cinnamon, старый GNOME) на время, пока озвучка звучит или на паузе.
`hold(wanted)` захватывает или отпускает, `stop` отпускает и отписывается. Нажатие приходит в `on_key` с именем кнопки
(`Play`, `Pause`); обрабатывает его [окно](window-and-view.md). Пока кнопки не захвачены, демон шлёт PlayPause плееру
MPRIS. В журнал (INFO) идут успешные захват и отпускание (`медиакнопки: GrabMediaPlayerKeys`, `…ReleaseMediaPlayerKeys`)
и каждое нажатие от демона (`медиакнопка Play для tts-player, кнопки захвачены`); неудача вызова — WARNING.
