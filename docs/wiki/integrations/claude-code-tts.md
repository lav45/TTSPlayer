---
type: Integration
title: "Голос персоны claude-tts"
description: "Первый запуск плеера переносит голос и скорость активной персоны ~/.claude-tts/config.json в его настройки"
sources:
  - resource: ../../../tts_player/claude_tts_config.py
  - resource: ../../../tests/test_claude_tts_config.py
verified: 2026-12-19T18:26:57Z
---

# Голос персоны claude-tts

claude-tts плеер не ставит и не зовёт. Если на машине остался его `~/.claude-tts/config.json` (каталог меняет
`--tts-config-dir` [плеера](../modules/window-and-view.md)), говорящий и скорость активной персоны переносятся в
[настройки плеера](../modules/settings-and-runtime.md) (`PlayerSettings.import_voice`), пока голоса в файле настроек
нет. Обычно это делает [install.sh client](../install/install-script.md#роль-client): он пишет id установленного голоса
вместе с говорящим и скоростью персоны из `~/.claude-tts/config.json` (голос персоны не берётся — в TTS сервисе голос с
другим id). Если установщик голос не записал, при первом запуске плеера переносятся голос, говорящий и скорость персоны.

`persona_voice` (`tts_player/claude_tts_config.py`) читает персону `personas[active_persona]`: `voice` ← `voice_sherpa`
(непустая строка), `speaker` ← `speaker_sherpa` (целое ≥ 0; `-1` claude-tts — «по умолчанию»), `speed` ← `speed`
(число). Чего нет или что не того вида — не входит; у персоны Piper sherpa-голоса нет — голос остаётся `supertonic-3`
настроек, а скорость переносится (тот же темп: TTS сервис синтезирует на 1.0 и ускоряет). Файла нет или он битый —
пусто, настройки не меняются.
