---
type: Module
title: "Синтез, счёт предложений и хранение"
description: "TextSpeaker, процессы synth_worker и sentence_count_worker, хранилище предложений, messages.json, очередь и настройки демона."
sources:
  - resource: ../../../tts_player/text_speaker.py
  - resource: ../../../tts_player/synth_worker.py
  - resource: ../../../tts_player/sentence_counter.py
  - resource: ../../../tts_player/sentence_count_worker.py
  - resource: ../../../tts_player/sentence_store.py
  - resource: ../../../tts_player/saved_messages.py
  - resource: ../../../tts_player/daemon_queue.py
  - resource: ../../../tts_player/daemon_settings.py
verified: 2026-12-19T00:00:01Z
---

# Синтез, счёт предложений и хранение

Демон claude-tts синтезирует озвучку сообщений; плеер отдаёт ему задачи, получает WAV предложений и хранит их. Свой
текст («Озвучка текста») синтезируется отдельным процессом без демона.

## Свой текст

`TextSpeaker` (`text_speaker.py`) запускает процесс `synth_worker` и пишет предложения в
`<runtime>/tts-player/text/<n>/`; готовые играют подряд своим `Playback` ([playback](playback.md)), пока остальные
синтезируются. Статус в `TextState`: пусто, остановлено, синтез, играет, пауза, ошибка; `sentence` — место звучащего
предложения в тексте для подсветки. `set_text` отменяет синтез и стирает каталог; `toggle_play_pause`, `seek`,
`shutdown`, `cleanup_leftovers` (остатки прошлых запусков). Статус synthesizing или playing держит главный плеер
(`Player.hold`), иначе `release` ([ядро](player-core.md)). Сбой синтеза — текст в `error`; готовое доигрывает и после
сбоя играет снова. Ворота [диктовки](dictation.md) закрыты — звук не пускается, запоминается предложение и позиция.

## synth_worker

`synth_worker.py` запускается интерпретатором claude-tts (`<python> -P synth_worker.py <out_dir>`), читает текст из
stdin целиком, режет на предложения (кончается точкой или переносом строки; пустые строки пропускаются) и пишет WAV по
одному. Он лидер своей группы процессов: плеер гасит группу целиком. В stdout строки JSON: `{"count"}`, затем по порядку
`{"index","path","duration","start","end"}`, затем `{"done": true}`; при сбое `{"error"}` и выход 1, выход 2 — не
импортируется `claude_code_tts`. Импортирует только stdlib и `claude_code_tts`.

## Счёт предложений

`SentenceCounter` (`sentence_counter.py`) — постоянный процесс `sentence_count_worker`; `count(text, on_count)`
присылает ответ `(n, starts)` в цикл GLib по порядку запросов. Процесс стартует с первым запросом, живёт до `stop`. Сбой
(не запустился, вышел, непонятный ответ, нет ответа за `TIMEOUT_S`) — одна строка WARNING, счётчик недоступен до конца
запуска, `on_broken` зовётся один раз. `sentence_count_worker.py` на каждую строку stdin `{"text"}` отвечает
`{"count", "starts"}` тем же делением на предложения, что у демона; пустой текст — 0. Конец stdin — выход 0, непонятный
запрос — выход 1, нет `claude_code_tts` — выход 2.

## Очередь демона и настройки демона

`DaemonQueue` (`daemon_queue.py`) `put(fields)` пишет задачу в `queue_dir/<время>_<id>.json` атомарно и возвращает id
(при `OSError` — `None`).

`DaemonSettings` (`daemon_settings.py`) читает и пишет `config.json` и `sessions.d/*.json` каталога claude-tts (по
умолчанию `~/.claude-tts`) в формате демона, чужие ключи не трогает. `load` даёт `VoiceSettings` (персоны, активная,
скорость), `active_voice` — `ActiveVoice` (персона, скорость и поля задачи демона), `save(persona, speed)` пишет выбор
плеера и чистит сессионные переопределения. Скорость — `SPEED_MIN`…`SPEED_MAX` (0.5–4.0). Ошибки — `SettingsError`.

## Хранение предложений

`SentenceStore` (`sentence_store.py`) владеет каталогом `store/`: `put` кладёт WAV атомарно под именем
`<recv_ns>_<task_id>_<имя WAV демона>`; `start` удаляет остатки прошлого запуска, кроме файлов, которые держат
сохранённые сообщения. `parse_sentence` разбирает имя файла. Имя прежнего вида читается с id `unknown`.

`SavedMessages` (`saved_messages.py`) — `messages.json`: снимок очередей между запусками
([QueueSnapshot](player-core.md)). `save` пишет атомарно (сбой — WARNING), `load` читает и удаляет файл (нет файла —
пустой снимок). Перезапуск плеера сохраняет текст и кэш; выход из сеанса — нет.
