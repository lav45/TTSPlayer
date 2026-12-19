---
type: Install
title: "Запуск плеера: bin/tts-player"
description: "bin/tts-player: скрипт запуска плеера, выбор Python"
sources:
  - resource: ../../../bin/tts-player
verified: 2026-12-19T18:04:26Z
---

# Запуск плеера: bin/tts-player

Bash-скрипт, работающий из любого каталога и через символическую ссылку (`~/.local/bin/tts-player`, её делает
[install.sh client](install-script.md#роль-client)). Корень проекта определяется по `readlink -f` самого скрипта и
добавляется в `PYTHONPATH`.

Python берётся из файла `.python` в корне (его пишет install.sh); без файла — `python3` из PATH. Все аргументы уходят
плееру: `python -m tts_player <аргументы>` (например, `--tray`; разбор — в [__main__](../modules/window-and-view.md)).
