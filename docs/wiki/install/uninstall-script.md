---
type: Install
title: "Удаление: uninstall.sh"
description: "uninstall.sh: роли server (Linux) и client (Linux и macOS), флаг --purge, что остаётся"
sources:
  - resource: ../../../uninstall.sh
  - resource: ../../../tests/test_install_server.py
  - resource: ../../../tests/test_install_client.py
verified: 2026-12-19T18:17:28Z
---

# Удаление: uninstall.sh

Запуск из клона: `./uninstall.sh <роль>… [--purge]`, роли `server` и `client`, можно обе. Снимает то, что поставил
[install.sh](install-script.md) той же ролью. Без роли — ошибка с подсказкой ролей; другие аргументы — ошибка; `-h`,
`--help` — справка. Сервис снимается, только если systemd видит юнит (`systemctl --user cat`): тогда
`systemctl --user disable --now` (контейнер останавливается, ссылка юнита снимается), иначе скрипт пишет, что сервис не
установлен. Ссылки убираются, только если ведут в этот клон; чужой файл остаётся.

## Роль server

Только Linux: на macOS — ошибка до первого шага. Из `settings.json` убираются только хуки `claude-code-hook` (хуки
прежнего плеера и чужие остаются); снимается сервис `tts-server`; убираются ссылки `~/.local/bin/tts-server-service` и
плагин OpenCode. С `--purge` — ещё `server/.env` и `bin/.env` хука. Данные сервера и образ Docker остаются.

## Роль client

1. Хуки прежнего плеера `tts-player-hook` убираются из `~/.claude/settings.json` (копия — `settings.json.bak-<дата>`);
   остальные хуки остаются.
2. Запущенный плеер останавливается (`kill`, ожидание до 5 с; не остановился — ошибка).
3. Снимается сервис `tts-service`; на macOS — контейнер под Docker Desktop:
   `docker compose -f compose.yaml -f compose.macos.yaml down` в `tts/`.
4. Ссылки `~/.local/bin/tts-player`, `tts-service-service` и `tts-player-hook` убираются.
5. С `--purge` — ещё каталоги данных плеера: настройки (`$XDG_CONFIG_HOME/tts-player`, без переменной
   `~/.config/tts-player`), состояние (`$XDG_STATE_HOME/tts-player`, без неё `~/.local/state/tts-player`), озвучка
   (`$XDG_CACHE_HOME/tts-player`, без неё `~/.cache/tts-player`), каталоги сеанса `tts-player` и `tts-player-opencode` в
   `$XDG_RUNTIME_DIR`; папка голосов (`TTS_VOICES_DIR` из `tts/.env`, без ключа или файла —
   `${XDG_DATA_HOME:-~/.local/share}/tts/voices`) и `tts/.env`.
6. Файл `.python` клона убирается.

Без `--purge` настройки и данные плеера, папка голосов и `tts/.env` остаются.

## Что остаётся

Образы Docker, системные пакеты и сам клон; каталог клона скрипт называет в конце. Повторный запуск безопасен: убранное
пропускается.
