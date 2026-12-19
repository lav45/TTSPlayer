---
type: Integration
title: "Голос персоны claude-tts"
description: "Первый запуск плеера переносит голос и скорость активной персоны ~/.claude-tts/config.json в его настройки"
sources:
  - resource: ../../../tts_player/claude_tts_config.py
  - resource: ../../../tests/test_claude_tts_config.py
verified: 2026-12-19T18:04:26Z
---

# Голос персоны claude-tts

claude-tts плеер не ставит и не зовёт. Если на машине остался его `~/.claude-tts/config.json` (каталог меняет
`--tts-config-dir` [плеера](../modules/window-and-view.md)), при первом запуске — голоса в файле настроек ещё нет —
голос и скорость активной персоны переносятся в [настройки плеера](../modules/settings-and-runtime.md)
(`PlayerSettings.import_voice`).

`persona_voice` (`tts_player/claude_tts_config.py`) читает персону `personas[active_persona]`: `voice` ← `voice_sherpa`
(непустая строка), `speaker` ← `speaker_sherpa` (целое ≥ 0; `-1` claude-tts — «по умолчанию»), `speed` ← `speed`
(число). Чего нет или что не того вида — не входит; у персоны Piper sherpa-голоса нет — голос остаётся `supertonic-3`
настроек, а скорость переносится (тот же темп: TTS сервис синтезирует на 1.0 и ускоряет). Файла нет или он битый —
пусто, настройки не меняются.
