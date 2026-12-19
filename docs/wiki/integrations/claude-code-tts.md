---
type: Integration
title: "Связь с claude-code-tts"
description: "Что плеер берёт у claude-code-tts: config.json для установщика, голос персоны при первом запуске, команда sink"
sources:
  - resource: ../../../tts_player/claude_tts_config.py
  - resource: ../../../tests/claude_tts_python.py
  - resource: ../../../tts_player/sink_command.py
verified: 2026-12-19T15:02:51Z
---

# Связь с claude-code-tts

claude-code-tts (форк в `~/Programs/claude-code-tts`) отдаёт плееру задачи хуков (`claude-tts speak`), а демон — звук
через `tts-player sink`; синтезирует плеер сам, через [TTS сервис](../modules/tts-service.md), и задач демону не ставит.
Хуки, которые зовут `claude-tts`, — в [хуках Claude Code](claude-code-hooks.md).

## Настройки в ~/.claude-tts/config.json

`tts_player/claude_tts_config.py` (зовёт install.sh) ставит:
- `mode` = `queue` — хуки отдают речь демону через плеер;
- `player_command` = `[<путь к bin/tts-player>, "sink"]` — демон отдаёт звук плееру, а не играет сам;
- персону `supertonic-3` ниже — только если её нет, и тогда она же становится `active_persona`; настроенная персона не
  меняется.

Персона `supertonic-3`: Supertonic 3, голос 3, русский, `speed` 1.7, `speed_method` `length_scale`, `max_chars` 10000,
`ai_type` `claude`. Остальные ключи не трогаются; запись атомарная. Нет файла — выход 1 (его создаёт установщик
claude-tts). `--remove` (uninstall.sh) убирает `player_command`, только если он ведёт в `tts-player sink`; режим и
персоны остаются.

## Команда sink

`tts-player sink [опции] <wav>` (`tts_player/sink_command.py`) — проигрыватель демона. Берёт последний аргумент как WAV
и отдаёт его плееру `POST /sentence` вместе с id задачи (`CLAUDE_TTS_MESSAGE_ID` от демона, если это 1–64 символа
`[0-9a-f]`, иначе `unknown`) и именем файла; звук играет плеер. Файлы объявлений демона (`tts_announce.wav`,
`tts_daemon_announce.wav`) пропускаются. Выход 1 — нет аргумента, WAV не читается, плеер не ответил или отказал; сбой
пишется в stderr и в syslog (тег `tts-player-sink`).

## Голос персоны при первом запуске

`persona_voice(path)` (`tts_player/claude_tts_config.py`) читает активную персону `config.json` для [настроек
плеера](../modules/settings-and-runtime.md) (`PlayerSettings.import_voice`, зовёт `__main__`, путь —
`--tts-config-dir`): `voice` ← `voice_sherpa` (непустая строка), `speaker` ← `speaker_sherpa` (целое ≥ 0; `-1` — «по
умолчанию» claude-tts), `speed` ← `speed` (число). Sherpa-голос задаёт только персона (общего ключа в `config.json`
нет); у персоны Piper его нет — голос остаётся `supertonic-3` настроек, а скорость переносится: Supertonic форк
синтезирует на 1.0 и ускоряет `atempo`, как TTS сервис, Piper — при проигрывании или `length_scale`, тот же темп. Чего
нет или что не того вида — не входит; файла нет или он битый — пусто. Синтез плеер ведёт через [TTS
сервис](../modules/tts-service.md), демон claude-tts ему не нужен.

## Интерпретатор claude-tts в тестах

`tests/claude_tts_python.py` находит интерпретатор окружения claude-tts по скрипту `claude-tts` в PATH: либо shebang
`#!<python>`, либо строка `'''exec' '<python>'` после `#!/bin/sh`. Другой shebang или нет скрипта — `None`. В нём
`test_daemon_interception` зовёт код демона, проверяя стык демона и `tts-player sink`.
