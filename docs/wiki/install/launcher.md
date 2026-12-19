---
type: Install
title: "Запуск плеера: bin/tts-player"
description: "bin/tts-player: скрипт запуска плеера, подкоманды session и sink, выбор Python"
sources:
  - resource: ../../../bin/tts-player
verified: 2026-12-18T23:58:29Z
---

# Запуск плеера: bin/tts-player

Bash-скрипт, работающий из любого каталога и через символическую ссылку (`~/.local/bin/tts-player`, её делает
[install.sh](install-script.md)). Корень проекта определяется по `readlink -f` самого скрипта и добавляется в
`PYTHONPATH`.

Python берётся из файла `.python` в корне (его пишет install.sh); без файла — `python3` из PATH.

Первый аргумент выбирает режим:

- `session ...` — `python -m tts_player.session_command`. Зовётся на каждом хуке, поэтому модуль лёгкий, без gi и
  плеера.
- `sink ...` — `python -m tts_player.sink_command`. Его зовёт демон claude-tts на каждое предложение (`player_command`);
  тоже без gi и плеера.
- иначе — `python -m tts_player <аргументы>`: сам плеер (например, `--tray`).
