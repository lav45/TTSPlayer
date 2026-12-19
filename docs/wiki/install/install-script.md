---
type: Install
title: "Установка и обновление: install.sh"
description: "install.sh: шаги установки на Linux (apt) и macOS (Homebrew), флаги, повторный запуск"
sources:
  - resource: ../../../install.sh
  - resource: ../../../tests/test_install_server.py
verified: 2026-12-19T12:42:15Z
---

# Установка и обновление: install.sh

Скрипт ставит и обновляет плеер на Linux (apt) и macOS (Homebrew). На других ОС выходит с ошибкой. Запуск — из клона:
`./install.sh [server]`. Удаление — [uninstall.sh](uninstall-script.md); запуск плеера — [bin/tts-player](launcher.md).

## Роли

- без роли — плеер на этой машине (шаги ниже; роль клиента);
- `server` — сервер на этой машине, см. [«Роль server»](#роль-server).

Другой аргумент без `--` — ошибка.

## Флаги

- `--claude-tts-source <источник uv>` — откуда ставить claude-tts; по умолчанию форк
  `git+https://github.com/lav45/claude-code-tts@lav45`.
- `--dir <каталог>` — куда клонировать репозиторий; только при запуске из канала, по умолчанию
  `~/.local/share/tts-player`.
- `-h`, `--help` — справка.

Любой другой аргумент — ошибка.

## Запуск из канала

`curl -fsSL https://raw.githubusercontent.com/lav45/TTSReader/master/install.sh | bash -s -- <флаги>`. Если у скрипта
нет файла, он клонирует `https://github.com/lav45/TTSReader.git` в каталог `--dir` (на Linux при отсутствии git ставит
его через apt-get; на macOS просит `xcode-select --install`) или, если там уже клон, делает `git pull --ff-only`. Затем
запускает `install.sh` из клона с теми же флагами. Непустой каталог, не являющийся клоном, — ошибка.

## Шаги

1. Системные пакеты. Linux: `python3-gi`, `gir1.2-gtk-3.0`, `gir1.2-gstreamer-1.0`, `gir1.2-gst-plugins-base-1.0`,
   `gstreamer1.0-plugins-base`, `gstreamer1.0-plugins-good`, `ffmpeg`, `pulseaudio-utils`, `curl`, плюс необязательный
   `gir1.2-xapp-1.0` (значок трея XApp; без него — Gtk.StatusIcon), если он есть в репозитории. Ставятся только
   недостающие, через `sudo apt-get install -y`. Без apt-get скрипт лишь называет нужные пакеты. macOS: `pygobject3`,
   `gtk+3`, `gstreamer`, `adwaita-icon-theme`, `ffmpeg` через `brew install`; без Homebrew — ошибка. Если ffmpeg нет в
   PATH терминала, выводится предупреждение: демон не замедлит Supertonic через atempo.
2. Python 3.10+ с PyGObject, GTK 3 и GStreamer. Его путь пишется в `.python` в корне клона; его читают
   `bin/tts-player*`. Не нашёлся — ошибка.
3. `uv` (ставится с astral.sh, если его нет) и `claude-tts` из источника: `uv tool install --force`.
4. Установщик claude-tts: если `~/.claude-tts/config.json` нет —
   `claude-tts-install --install --yes --no-daemon-restart`; затем всегда `claude-tts-install --enable-sherpa --yes`.
5. Модель Supertonic 3 (~130 МБ) в `~/.claude-tts/sherpa-models/supertonic-3`. Уже есть `tts.json` и `voice.bin` —
   пропуск. Иначе архив скачивается, сверяется SHA-256 (несовпадение — ошибка) и распаковывается.
6. Ссылки `~/.local/bin/tts-player` и `~/.local/bin/tts-player-hook` на `bin/` клона.
7. Настройки claude-tts (`tts_player.claude_tts_config`) и хуки Claude Code (`tts_player.claude_settings`, в
   `~/.claude/settings.json`).
8. Перезапуск: запущенный демон — `claude-tts daemon restart` (вывод в `~/.claude-tts/daemon-restart.log`); запущенный
   плеер останавливается и стартует снова как `tts-player --tray` с журналом в `player.log` каталога состояния. Не
   запущены — их поднимет хук SessionStart.

Если `~/.local/bin` нет в PATH, скрипт в конце просит выполнить `uv tool update-shell` и перезапустить терминал и Claude
Code.

## Роль server

`./install.sh server` вместо шагов 1–8: системные пакеты, Python с PyGObject, uv и claude-tts не ставятся. Только Linux
(на другой ОС — ошибка, ничего не записано). Нет `docker` или `systemctl` в PATH — ошибка до первого шага, ничего не
записано; скрипт их не ставит. `--claude-tts-source` вместе с `server` — ошибка. Шаги:

1. `server/.env` из `server/.env.example`, только если файла нет.
2. Адрес сервера для хука: `bin/.env` с `TTS_SERVER_URL=http://<адрес>:<порт>`, только если файла нет. Адрес и порт —
   `TTS_SERVER_HOST` и `TTS_SERVER_PORT` из `server/.env` (нет ключа — `127.0.0.1` и `8737`, как в `ports`
   `server/compose.yaml`); `0.0.0.0` (все адреса хоста) — `127.0.0.1`. Значения не исполняются
   ([хук](../integrations/claude-code-hook.md#адрес)).
3. Образ сервера из текущего кода клона: `server/systemd/tts-server-service build` (`docker compose build`).
4. Ссылка `~/.local/bin/tts-server-service` на `server/systemd/tts-server-service`; `systemctl --user link` юнита
   `server/systemd/tts-server.service`, `systemctl --user enable` и `systemctl --user restart tts-server.service`:
   запущенный сервис перезапускается на новом образе, остановленный — запускается.
5. Хуки Claude Code: системный `python3 -m tts_player.claude_settings <клон>/bin/claude-code-hook` пишет в
   `~/.claude/settings.json` шесть записей ([хуки](../integrations/claude-code-hooks.md)); хуки `tts-player-hook`
   заменяются, чужие остаются.
6. Плагин OpenCode: ссылка `~/.config/opencode/plugins/tts-player` на `integrations/opencode/tts-player`
   ([плагин](../integrations/opencode-plugin.md)); если там не ссылка, а настоящий файл или каталог, он остаётся.

Transcript Claude Code сервер читает через том compose (см. [сервер](../modules/server.md)). Повторный запуск —
обновление сервера: образ собирается заново и сервис перезапускается; хуки не дублируются, готовые `server/.env` и
`bin/.env` не трогаются (порт в `server/.env` поменяли после установки — `bin/.env` правится вручную).

## Повторный запуск

Повторный запуск — обновление: каждый шаг сначала проверяет, сделан ли он. Сбой шага — сообщение и выход с кодом 1;
сделанные шаги остаются, повторный запуск их пропускает.
