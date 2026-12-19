---
type: Install
title: "Удаление: uninstall.sh"
description: "uninstall.sh: что убирает, флаги --purge и --claude-tts, что остаётся"
sources:
  - resource: ../../../uninstall.sh
  - resource: ../../../tests/test_install_server.py
verified: 2026-12-19T12:42:15Z
---

# Удаление: uninstall.sh

Запуск из клона: `./uninstall.sh [server] [--purge] [--claude-tts]`. Снимает то, что поставил
[install.sh](install-script.md). Другие аргументы — ошибка; `-h`, `--help` — справка.

## Шаги

1. Хуки плеера убираются из `~/.claude/settings.json` (копия — `settings.json.bak-<дата>`); чужие хуки остаются.
2. Из `~/.claude-tts/config.json` убирается `player_command` плеера: демон снова играет звук сам.
3. Запущенный плеер останавливается (`kill`, ожидание до 5 с; не остановился — ошибка). Запущенный демон перезапускается
   без плеера (при `--claude-tts` — останавливается).
4. Ссылки `~/.local/bin/tts-player`, `~/.local/bin/tts-player-hook` и плагин OpenCode
   `~/.config/opencode/plugins/tts-player` убираются, только если ведут в этот клон; чужой файл остаётся.
5. Файл `.python` клона убирается.

## Роль server

`./uninstall.sh server` вместо шагов выше снимает то, что поставил `install.sh server`: убирает из `settings.json`
только хуки `claude-code-hook` (хуки плеера и чужие остаются); если юнит `tts-server.service` виден systemd
(`systemctl --user cat`) — `systemctl --user disable --now` (контейнер останавливается, ссылка юнита снимается), иначе
пишет, что сервис не установлен; убирает ссылки `~/.local/bin/tts-server-service` и плагин OpenCode, если они ведут в
этот клон. `server/.env`, `bin/.env` хука, данные сервера и образ Docker остаются; с `--purge` убираются ещё
`server/.env` и `bin/.env`. С `--claude-tts` — ошибка.

## Флаги

- `--purge` — ещё настройки плеера (`$XDG_CONFIG_HOME/tts-player`, без переменной `~/.config/tts-player`) и каталоги
  состояния сеанса `tts-player` и `tts-player-opencode` в каталоге выполнения.
- `--claude-tts` — ещё claude-tts целиком: `claude-tts-install --uninstall`, `uv tool uninstall` для `claude-code-tts` и
  `piper-tts` (если стоят), удаление `~/.claude-tts` (настройки, голоса, модель Supertonic).

## Что остаётся

Системные пакеты, uv и сам клон; каталог клона скрипт называет в конце. Если claude-tts оставлен, скрипт напоминает:
озвучки в Claude Code нет, пока его хуки не вписаны снова (`claude-tts-install --upgrade`).

Повторный запуск безопасен: убранное пропускается.
