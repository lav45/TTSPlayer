---
type: Module
title: "Синтез, деление на предложения и хранение"
description: "Synthesizer и TextSpeaker синтезируют через TTS сервис К5, SentenceSplitter делит текст сообщения, хранилище предложений и messages.json."
sources:
  - resource: ../../../tts_player/synthesizer.py
  - resource: ../../../tts_player/sentence_splitter.py
  - resource: ../../../tts_player/text_speaker.py
  - resource: ../../../tts_player/sentence_store.py
  - resource: ../../../tts_player/saved_messages.py
  - resource: ../../../tests/test_synthesizer.py
  - resource: ../../../tests/test_sentence_splitter.py
  - resource: ../../../tests/test_text_speaker.py
verified: 2026-12-19T15:02:51Z
---

# Синтез, деление на предложения и хранение

Сообщения и свой текст («Озвучка текста») синтезирует [TTS сервис](tts-service.md) через [TtsClient](tts-client.md):
один `POST /synthesize` — одно предложение, голос — из [настроек плеера](settings-and-runtime.md). Плеер хранит WAV
предложений и снимок очередей между запусками.

## Synthesizer

`Synthesizer(client, store)` (`synthesizer.py`) — синтез сообщений для [Player](player-core.md):
`put(sentences, voice, session_id)` ставит задачу и сразу возвращает её id. Один фоновый поток синтезирует задачи строго
по одной в порядке постановки (на этот порядок опирается `TaskOrder` очередей), предложения задачи — по порядку. Готовое
предложение ложится в `store/` под именем `<recv_ns>_<id>_tts_queue_<сессия>_<id>_s<номер>.wav` и приходит в
`on_sentence` (`Player.take_sentence`); сбой предложения (TtsError, файл не записан) — строка WARNING, неожиданная
ошибка — ERROR с трассировкой, и в обоих случаях `on_failed(id, номер, причина)`: поток не останавливается, остальные
предложения задачи синтезируются дальше. Колбэки зовутся в главном цикле GLib (`GLib.idle_add`); после `stop` (выход
плеера) — нет, идущий запрос поток не ждёт.

`speak(text, voice)` — синтез одного текста в потоке вызывающего (свой текст). Голос — `pick_voice(голоса, voice)`;
список `GET /voices` запоминается и спрашивается заново после сбоя синтеза и когда голоса настроек в нём нет: выбранный,
если он есть в `GET /voices`; нет — первый доступный; говорящий и язык выбранного остаются, если они есть у голоса,
иначе — первые его; голосов нет — TtsError. Тем же правилом экран настроек показывает, каким голосом звучит синтез
([окно](window-and-view.md)).

## Деление на предложения

`SentenceSplitter` (`sentence_splitter.py`): `split(text, on_split)` отвечает `speech_sentences(text)` ([подготовка
текста](tts-client.md)) шагом главного цикла позже, по порядку запросов; `stop` снимает ждущие ответы. Владелец —
Player.

## Свой текст

`TextSpeaker` (`text_speaker.py`) делит текст на предложения (`text_sentences`: каждая непустая строка —
`split_sentences` отдельно, место предложения в тексте для подсветки) и синтезирует их в фоновом потоке
(`Synthesizer.speak` голосом `Player.voice`) в `<runtime>/tts-player/text/<n>/<номер>.wav` (через `.part.wav`); готовые
играют подряд своим `Playback` ([playback](playback.md)), пока остальные синтезируются. Статус в `TextState`: пусто,
остановлено, синтез, играет, пауза, ошибка; `sentence` — место звучащего предложения в тексте для подсветки. `set_text`
отменяет синтез (его ответы выбрасываются, запрос не ждётся) и стирает каталог; `toggle_play_pause`, `seek`, `shutdown`,
`cleanup_leftovers` (остатки прошлых запусков). Статус synthesizing или playing держит главный плеер (`Player.hold`),
иначе `release` ([ядро](player-core.md)). Сбой синтеза — `предложение <номер>: <причина>` в `error`, дальше синтез не
идёт; готовое доигрывает и после сбоя играет снова, без готового play синтезирует заново. Ворота
[диктовки](dictation.md) закрыты — звук не пускается, запоминается предложение и позиция.

## Хранение предложений

`SentenceStore` (`sentence_store.py`) владеет каталогом `store/`: `put` кладёт WAV атомарно под именем
`<recv_ns>_<task_id>_<имя WAV>`; `start` удаляет остатки прошлого запуска, кроме файлов, которые держат сохранённые
сообщения. `parse_sentence` разбирает имя файла. Имя прежнего вида читается с id `unknown`.

`SavedMessages` (`saved_messages.py`) — `messages.json`: снимок очередей между запусками
([QueueSnapshot](player-core.md)). `save` пишет атомарно (сбой — WARNING), `load` читает и удаляет файл (нет файла —
пустой снимок). Перезапуск плеера сохраняет текст и кэш; выход из сеанса — нет. У сообщения хранится голос кэша
(`voice`: голос, говорящий, язык, скорость), задачи и отданные по одному предложения (`pieces`); деление на предложения
не хранится — его заново запрашивает Player.start. Файл прежних версий (`persona`, `speed` демона) читается с
неизвестным голосом: начало проигрывания переозвучит сообщение.
