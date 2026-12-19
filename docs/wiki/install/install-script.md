---
type: Install
title: "Установка и обновление: install.sh"
description: "install.sh: шаги установки на Linux (apt) и macOS (Homebrew), флаги, повторный запуск"
sources:
  - resource: ../../../install.sh
verified: 2026-12-18T23:58:29Z
---

# Установка и обновление: install.sh

Скрипт ставит и обновляет плеер на Linux (apt) и macOS (Homebrew). На других ОС выходит с ошибкой. Запуск — из клона:
`./install.sh`. Удаление — [uninstall.sh](uninstall-script.md); запуск плеера — [bin/tts-player](launcher.md).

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

## Повторный запуск

Повторный запуск — обновление: каждый шаг сначала проверяет, сделан ли он. Сбой шага — сообщение и выход с кодом 1;
сделанные шаги остаются, повторный запуск их пропускает.
