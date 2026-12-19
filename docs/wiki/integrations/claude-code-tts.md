---
type: Integration
title: "Связь с claude-code-tts"
description: "Как плеер подключается к claude-code-tts: config.json, команда sink, интерпретатор воркеров"
sources:
  - resource: ../../../tts_player/claude_tts_config.py
  - resource: ../../../tts_player/claude_tts_python.py
  - resource: ../../../tts_player/sink_command.py
verified: 2026-12-18T23:58:29Z
---

# Связь с claude-code-tts

Плеер работает поверх claude-code-tts (форк в `~/Programs/claude-code-tts`): тот синтезирует речь и держит демон, плеер
принимает задачи и звук. Хуки, которые зовут `claude-tts`, — в [хуках Claude Code](claude-code-hooks.md).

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

## Интерпретатор воркеров

`tts_player/claude_tts_python.py` находит интерпретатор окружения claude-tts по скрипту `claude-tts` в PATH: либо
shebang `#!<python>`, либо строка `'''exec' '<python>'` после `#!/bin/sh`. Другой shebang (например
`/usr/bin/env python3`) или нет скрипта — `None`. В этом интерпретаторе воркеры плеера импортируют `claude_code_tts`.
