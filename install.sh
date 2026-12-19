#!/usr/bin/env bash
#
# install.sh — установка и обновление TTS Player по ролям: client — Linux (apt) и macOS (Homebrew), server — только
# Linux (сервис ставится в systemd).
#
# Запуск из клона репозитория: ./install.sh <роль>… — роли server и client, можно обе: ./install.sh server client.
# Без роли — ошибка с подсказкой ролей.
# Без клона — из канала:
#   curl -fsSL https://raw.githubusercontent.com/lav45/TTSReader/master/install.sh \
#       | bash -s -- [--dir <каталог>] <роль>…
# Тогда скрипт клонирует репозиторий в --dir (по умолчанию ~/.local/share/tts-player) или
# обновляет уже клонированный (git pull --ff-only) и запускает install.sh из клона.
# Повторный запуск — обновление: каждый шаг сначала смотрит, сделан ли он.
# Нет docker (на Linux — и systemctl), роль server на macOS — ошибка до первого шага любой роли.
#
# Роль server — сервер сообщений на этой машине:
#  s1. server/.env из server/.env.example, если его нет;
#  s2. bin/.env хука, если его нет: TTS_SERVER_URL по адресу и порту на хосте из server/.env;
#  s3. образ сервера из текущего кода клона (tts-server-service build);
#  s4. ссылка ~/.local/bin/tts-server-service и сервис systemd tts-server (systemctl --user link, enable, restart:
#      запущенный сервис перезапускается на новом образе, остановленный — запускается);
#  s5. хуки ~/.claude/settings.json на bin/claude-code-hook <событие> (прежние хуки озвучки заменяются);
#  s6. плагин OpenCode: ссылка ~/.config/opencode/plugins/tts-player.
#
# Роль client — плеер и TTS сервис на этой машине:
#  c1. системные пакеты: Linux (apt) — GTK 3, GStreamer, PyGObject, pactl, curl; macOS (brew) — pygobject3, gtk+3,
#      gstreamer, adwaita-icon-theme;
#  c2. Python с PyGObject — его путь пишется в .python репозитория (читает bin/tts-player);
#  c3. tts/.env из tts/.env.example, если его нет; папка голосов (TTS_VOICES_DIR из tts/.env, без него
#      ~/.local/share/tts/voices);
#  c4. образ TTS сервиса; Linux — ссылка ~/.local/bin/tts-service-service и сервис systemd tts-service (как s3–s4);
#      macOS — контейнер под Docker Desktop: docker compose up -d с tts/compose.macos.yaml (restart: unless-stopped);
#  c5. голосов в папке нет — supertonic-3 скачивается через каталог TTS сервиса; сервис не ответил — подсказка скачать
#      голос в настройках плеера; голос — в настройки плеера, если там его ещё нет;
#  c6. ссылка ~/.local/bin/tts-player; хуки прежнего плеера (tts-player-hook) убираются из ~/.claude/settings.json,
#      их ссылка — из ~/.local/bin; запущенный демон claude-tts прежней установки останавливается;
#  c7. запущенный плеер перезапускается — с новым кодом.
#
# Сбой шага — сообщение и выход 1; сделанные шаги остаются, повторный запуск их пропустит.

set -euo pipefail

APT_PACKAGES=(python3-gi gir1.2-gtk-3.0 gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0
    gstreamer1.0-plugins-base gstreamer1.0-plugins-good pulseaudio-utils curl)
APT_OPTIONAL=(gir1.2-xapp-1.0)  # значок трея XApp; без него — Gtk.StatusIcon
BREW_PACKAGES=(pygobject3 gtk+3 gstreamer adwaita-icon-theme)

REPO_URL="https://github.com/lav45/TTSReader.git"
DEFAULT_DIR="$HOME/.local/share/tts-player"
BIN_DIR="$HOME/.local/bin"

step() { printf '\n==> %s\n' "$*"; }
fail() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

ARGS=("$@")
TARGET_DIR=""
SERVER=0
CLIENT=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        server) SERVER=1; shift ;;
        client) CLIENT=1; shift ;;
        --dir) [ "$#" -ge 2 ] || fail "--dir без значения"
            TARGET_DIR="$2"; shift 2 ;;
        -h | --help)
            if [ -n "${BASH_SOURCE[0]:-}" ]; then
                sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            else
                echo "Справка: https://github.com/lav45/TTSReader#установка"
            fi
            exit 0 ;;
        *) fail "неизвестный аргумент: $1 (см. --help)" ;;
    esac
done

[ "$SERVER" = 1 ] || [ "$CLIENT" = 1 ] ||
    fail "укажите роль: server (сервер, хуки Claude Code, плагин OpenCode), client (плеер и TTS сервис)" \
        "или обе — ./install.sh server client"

OS="$(uname -s)"
case "$OS" in
    Linux | Darwin) ;;
    *) fail "ОС $OS не поддерживается: только Linux и macOS" ;;
esac
[ "$OS" = Linux ] || [ "$SERVER" = 0 ] || fail "роль server — только Linux: сервис сервера ставится в systemd"

# Скрипт пришёл из канала (curl … | bash): файла у него нет, BASH_SOURCE пуст. Тогда — клон
# репозитория и его install.sh; stdin клону — терминал, а не остаток скрипта в канале.
bootstrap() {
    local dir="${TARGET_DIR:-$DEFAULT_DIR}"
    if ! command -v git > /dev/null; then
        if [ "$OS" = Darwin ]; then
            fail "нет git: выполните xcode-select --install и запустите снова"
        fi
        command -v apt-get > /dev/null || fail "нет git: поставьте его и запустите снова"
        step "git"
        sudo apt-get install -y git < /dev/tty
    fi
    if [ -d "$dir/.git" ]; then
        step "Обновление $dir"
        git -C "$dir" pull --ff-only
    else
        [ ! -e "$dir" ] || [ -z "$(ls -A "$dir")" ] || fail "$dir не пуст и не клон репозитория: укажите --dir"
        step "Клон $REPO_URL в $dir"
        mkdir -p "$(dirname "$dir")"
        git clone "$REPO_URL" "$dir"
    fi
    local tty=/dev/null
    { : < /dev/tty; } 2> /dev/null && tty=/dev/tty
    exec bash "$dir/install.sh" "${ARGS[@]+"${ARGS[@]}"}" < "$tty"
}

if [ -z "${BASH_SOURCE[0]:-}" ]; then
    bootstrap
fi
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
[ -z "$TARGET_DIR" ] || [ "$(cd "$TARGET_DIR" 2> /dev/null && pwd -P)" = "$REPO" ] ||
    fail "--dir — только при запуске из канала; этот install.sh лежит в $REPO"

install_linux_packages() {
    if ! command -v apt-get > /dev/null; then
        echo "apt-get нет: поставьте пакетным менеджером дистрибутива аналоги ${APT_PACKAGES[*]}"
        return 0
    fi
    local missing=() package
    for package in "${APT_PACKAGES[@]}"; do
        dpkg -s "$package" > /dev/null 2>&1 || missing+=("$package")
    done
    for package in "${APT_OPTIONAL[@]}"; do
        if ! dpkg -s "$package" > /dev/null 2>&1 && apt-cache show "$package" > /dev/null 2>&1; then
            missing+=("$package")
        fi
    done
    if [ "${#missing[@]}" -eq 0 ]; then
        echo "пакеты уже стоят"
        return 0
    fi
    echo "ставлю: ${missing[*]}"
    sudo apt-get install -y "${missing[@]}"
}

install_macos_packages() {
    command -v brew > /dev/null || fail "нет Homebrew: поставьте его по https://brew.sh и запустите снова"
    local missing=() package
    for package in "${BREW_PACKAGES[@]}"; do
        brew list --formula "$package" > /dev/null 2>&1 || missing+=("$package")
    done
    if [ "${#missing[@]}" -eq 0 ]; then
        echo "пакеты уже стоят"
        return 0
    fi
    echo "ставлю: ${missing[*]}"
    brew install "${missing[@]}"
}

# Python 3.10+ (код плеера пишет типы как `str | None`), в котором есть PyGObject с GTK 3 и
# GStreamer: apt ставит его для системного python3, brew — для своего python3.N, под который
# собран pygobject3 (он может не совпадать с python3 brew по умолчанию).
find_python() {
    local candidates=() python
    if [ "$OS" = Darwin ]; then
        candidates+=("$(brew --prefix)/bin/python3")
        for python in "$(brew --prefix)"/bin/python3.[0-9]*; do
            [[ "$python" == *-config ]] || candidates+=("$python")
        done
    else
        candidates+=(/usr/bin/python3)
    fi
    candidates+=("$(command -v python3 || true)")
    for python in "${candidates[@]}"; do
        [ -n "$python" ] && [ -x "$python" ] || continue
        if "$python" -c 'import sys; assert sys.version_info >= (3, 10)
import gi; gi.require_version("Gtk", "3.0"); gi.require_version("Gst", "1.0")
from gi.repository import Gtk, Gst' > /dev/null 2>&1; then
            echo "$python"
            return 0
        fi
    done
    return 1
}

player_module() {
    PYTHONPATH="$REPO" "$PYTHON" -m "$@"
}

# PID запущенного плеера (держит блокировку экземпляра) или пусто.
player_pid() {
    PYTHONPATH="$REPO" "$PYTHON" -c 'from tts_player.instance import Instance, is_locked
from tts_player.runtime_dir import runtime_dir
runtime = runtime_dir()
if runtime is not None and is_locked(runtime):
    print(Instance.holder_pid(runtime) or "")'
}

player_log() {
    PYTHONPATH="$REPO" "$PYTHON" -c 'from tts_player.runtime_dir import player_log_path, runtime_dir
print(player_log_path(runtime_dir()))'
}

# Значение ключа $2 в файле .env $1 (последнее), без исполнения; нет ключа — пусто.
env_value() {
    local line value=""
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            "$2"=?*) value="${line#"$2"=}" ;;
        esac
    done < "$1"
    printf '%s' "$value"
}

# Адрес контейнера для запросов с этой машины: адрес на хосте $1 (пусто или 0.0.0.0, все адреса хоста, — 127.0.0.1) и
# порт $2.
host_url() {
    local host="${1:-127.0.0.1}"
    [ "$host" != 0.0.0.0 ] || host=127.0.0.1
    printf 'http://%s:%s\n' "$host" "$2"
}

# Адрес сервера для хука по server/.env ($1): TTS_SERVER_HOST и TTS_SERVER_PORT (нет ключа — значение по умолчанию из
# ports в server/compose.yaml).
server_url() {
    local port
    port="$(env_value "$1" TTS_SERVER_PORT)"
    host_url "$(env_value "$1" TTS_SERVER_HOST)" "${port:-8737}"
}

# Адрес TTS сервиса по tts/.env ($1): TTS_SERVICE_HOST и TTS_SERVICE_PORT (нет ключа — как в ports tts/compose.yaml).
tts_service_url() {
    local port
    port="$(env_value "$1" TTS_SERVICE_PORT)"
    host_url "$(env_value "$1" TTS_SERVICE_HOST)" "${port:-8738}"
}

# Папка голосов на хосте по tts/.env ($1): TTS_VOICES_DIR, без него — как в volumes tts/compose.yaml.
voices_dir() {
    local dir
    dir="$(env_value "$1" TTS_VOICES_DIR)"
    printf '%s\n' "${dir:-${XDG_DATA_HOME:-$HOME/.local/share}/tts/voices}"
}

# id голоса, который уже есть в папке $1: подпапка с tts.json и voice.bin (так голос опознаёт TTS сервис), с
# supertonic-3 в имени — первой; голоса нет — пусто.
present_voice() {
    local voice found=""
    for voice in "$1"/*/; do
        [ -f "$voice/tts.json" ] && [ -f "$voice/voice.bin" ] || continue
        voice="$(basename "$voice")"
        case "$voice" in
            *supertonic-3*) printf '%s\n' "$voice"; return 0 ;;
        esac
        [ -n "$found" ] || found="$voice"
    done
    [ -z "$found" ] || printf '%s\n' "$found"
}

# Голос для плеера — в VOICE_ID. Голос уже есть в папке $1 — он; иначе supertonic-3 скачивается через каталог TTS
# сервиса по адресу $2 (запущенный сервис отвечает не сразу: curl повторяет запрос до 30 с). Сервис не ответил или
# скачивание не удалось — VOICE_ID пуст, установка идёт дальше, голос скачивается в настройках плеера.
VOICE_ID=""
install_first_voice() {
    local voices="$1" url="$2" catalog id
    VOICE_ID="$(present_voice "$voices")"
    if [ -n "$VOICE_ID" ]; then
        echo "голос $VOICE_ID уже есть в $voices"
        return 0
    fi
    if ! catalog="$(curl -fsS --retry 30 --retry-connrefused --retry-delay 1 "$url/voices/catalog")"; then
        voice_hint "TTS сервис $url не ответил"
        return 0
    fi
    id="$(printf '%s' "$catalog" | "$PYTHON" -c 'import json, sys
print(next((voice["id"] for voice in json.load(sys.stdin) if "supertonic-3" in voice["id"]), ""))')" || id=""
    if [ -z "$id" ]; then
        voice_hint "в каталоге TTS сервиса нет supertonic-3"
        return 0
    fi
    echo "скачиваю $id (~130 МБ)"
    # дольше 600 с сервис сам не качает голос (DOWNLOAD_DEADLINE клиента TTS сервиса): запрос ждёт с запасом
    if ! curl -fsS -X POST --max-time 660 "$url/voices/$id" > /dev/null; then
        voice_hint "TTS сервис не скачал $id"
        return 0
    fi
    VOICE_ID="$id"
    echo "голос $id — в $voices"
}

# Голос $1 — в настройки плеера, если голоса там ещё нет (выбор пользователя остаётся), вместе с говорящим и скоростью
# активной персоны claude-tts (~/.claude-tts/config.json, если есть): установщик пишет голос до первого запуска плеера,
# и перенос персоны при запуске голос в файле уже застал бы. Голос персоны не берётся — в сервисе голос $1. Печатает
# голос настроек.
player_voice() {
    PYTHONPATH="$REPO" "$PYTHON" -c 'import os, sys
from pathlib import Path
from tts_player.claude_tts_config import persona_voice
from tts_player.player_settings import PlayerSettings
settings = PlayerSettings(PlayerSettings.default_path(os.environ))
persona = persona_voice(Path.home() / ".claude-tts" / "config.json")
settings.import_voice({**persona, "voice": sys.argv[1]})
prefs = settings.load()
print(f"голос плеера: {prefs.voice}, говорящий {prefs.speaker}, скорость {prefs.speed:g}")' "$1"
}

# Демон прежней установки claude-tts (его pid — в ~/.claude-tts/daemon.pid) жив — остановить: плеер его больше не зовёт.
# Файлы ~/.claude-tts не трогаются.
stop_claude_tts_daemon() {
    local pid_file="$HOME/.claude-tts/daemon.pid"
    command -v claude-tts > /dev/null || return 0
    [ -f "$pid_file" ] && kill -0 "$(cat "$pid_file")" 2> /dev/null || return 0
    if claude-tts daemon stop < /dev/null > /dev/null 2>&1; then
        echo "демон claude-tts остановлен: плеер его больше не зовёт"
    else
        echo "ВНИМАНИЕ: демон claude-tts не остановился (claude-tts daemon stop)"
    fi
}

voice_hint() {
    printf 'ВНИМАНИЕ: голос не скачан (%s). Скачайте его в плеере: настройки, «Голоса в каталоге»,\n' "$1"
    printf '«Скачать» у sherpa-onnx-supertonic-3-….\n'
}

# .env контейнера в каталоге $1 — из .env.example, если его нет; готовый не трогается.
make_env() {
    if [ -f "$1/.env" ]; then
        echo "$1/.env уже есть"
    else
        cp "$1/.env.example" "$1/.env"
        echo "$1/.env — из .env.example"
    fi
}

# Контейнер $2 из каталога $1 (compose.yaml, systemd/$2-service, systemd/$2.service): образ из текущего кода клона,
# ссылка ~/.local/bin/$2-service (её зовёт юнит) и сервис systemd. restart, а не enable --now: запущенный сервис иначе
# остался бы на прежнем образе.
install_unit() {
    local dir="$1" name="$2"
    step "Образ $name"
    "$dir/systemd/$name-service" build

    step "Сервис systemd $name"
    mkdir -p "$BIN_DIR"
    ln -sfn "$dir/systemd/$name-service" "$BIN_DIR/$name-service"
    systemctl --user link "$dir/systemd/$name.service"
    systemctl --user enable "$name.service"
    systemctl --user restart "$name.service"
}

# macOS: systemd нет — контейнер TTS сервиса держит Docker Desktop: образ из текущего кода клона, затем
# docker compose up -d с tts/compose.macos.yaml (restart: unless-stopped — поднимается вместе с Docker Desktop); up -d
# пересоздаёт контейнер на новом образе.
install_compose_service() {
    step "Образ tts-service"
    "$REPO/tts/systemd/tts-service-service" build

    step "Контейнер tts-service под Docker Desktop"
    (cd "$REPO/tts" && docker compose -f compose.yaml -f compose.macos.yaml up -d)
}

# Роль server. Хуки пишет системный python3: модулям tts_player хватает стандартной библиотеки.
install_server() {
    local server="$REPO/server" plugin="$HOME/.config/opencode/plugins/tts-player" hook_env="$REPO/bin/.env"

    step "Настройки сервера"
    make_env "$server"

    step "Адрес сервера для хука"
    if [ -f "$hook_env" ]; then
        echo "$hook_env уже есть"
    else
        echo "TTS_SERVER_URL=$(server_url "$server/.env")" > "$hook_env"
        echo "$hook_env — $(cat "$hook_env")"
    fi

    install_unit "$server" tts-server

    step "Хуки Claude Code"
    PYTHONPATH="$REPO" python3 -m tts_player.claude_settings "$REPO/bin/claude-code-hook"

    step "Плагин OpenCode"
    if [ -e "$plugin" ] && [ ! -L "$plugin" ]; then
        echo "$plugin — не ссылка, оставлен"
    else
        mkdir -p "$(dirname "$plugin")"
        ln -sfn "$REPO/integrations/opencode/tts-player" "$plugin"
        echo "$plugin"
    fi

    printf '\nГотово. Сервер поднимается сервисом tts-server; хуки подхватят новые сессии Claude Code.\n'
}

# Роль client: плеер на этой машине.
install_client() {
    step "Системные пакеты"
    if [ "$OS" = Darwin ]; then install_macos_packages; else install_linux_packages; fi

    step "Python с PyGObject"
    PYTHON="$(find_python)" || fail "не нашёл python3 3.10+ с PyGObject, GTK 3 и GStreamer (import gi не прошёл)"
    echo "$PYTHON" > "$REPO/.python"
    echo "$PYTHON — записан в $REPO/.python"

    step "Настройки TTS сервиса"
    make_env "$REPO/tts"

    step "Папка голосов"
    local voices
    voices="$(voices_dir "$REPO/tts/.env")"
    mkdir -p "$voices"
    echo "$voices"

    if [ "$OS" = Darwin ]; then install_compose_service; else install_unit "$REPO/tts" tts-service; fi

    step "Голос"
    install_first_voice "$voices" "$(tts_service_url "$REPO/tts/.env")"
    [ -z "$VOICE_ID" ] || player_voice "$VOICE_ID"

    step "Ссылки в $BIN_DIR"
    mkdir -p "$BIN_DIR"
    ln -sfn "$REPO/bin/tts-player" "$BIN_DIR/tts-player"
    echo "$BIN_DIR/tts-player"
    # ссылка прежнего хука плеера: его скрипта в клоне больше нет
    local old_hook="$BIN_DIR/tts-player-hook"
    if [ -L "$old_hook" ] && [ "$(readlink "$old_hook")" = "$REPO/bin/tts-player-hook" ]; then
        rm -f "$old_hook"
        echo "$old_hook убран"
    fi

    step "Прежние хуки плеера и демон claude-tts"
    player_module tts_player.claude_settings --remove
    stop_claude_tts_daemon

    step "Перезапуск запущенного плеера"
    local pid
    pid="$(player_pid)"
    if [ -n "$pid" ]; then
        kill "$pid"
        for _ in $(seq 20); do kill -0 "$pid" 2> /dev/null || break; sleep 0.25; done
        # своя сессия (setsid), как у перезапуска в CLAUDE.md: плеер не держится за терминал установки; на macOS
        # setsid нет — nohup
        if command -v setsid > /dev/null; then
            setsid "$BIN_DIR/tts-player" --tray < /dev/null >> "$(player_log)" 2>&1 &
        else
            nohup "$BIN_DIR/tts-player" --tray < /dev/null >> "$(player_log)" 2>&1 &
        fi
        echo "плеер перезапущен"
    else
        echo "плеер не запущен — запуск: $BIN_DIR/tts-player"
    fi

    printf '\nГотово. Плеер берёт сессии с серверов из своих настроек, синтез — у TTS сервиса tts-service.\n'
}

# Обе роли ставят контейнер: на Linux — сервисом systemd, на macOS (только client) — под Docker Desktop. Проверка — до
# первого шага любой роли, чтобы не ставить роль наполовину.
command -v docker > /dev/null || fail "нет docker — поставьте Docker с плагином compose и запустите снова"
[ "$OS" = Darwin ] || command -v systemctl > /dev/null || fail "нет systemctl — сервисы ставятся в systemd"

[ "$SERVER" = 0 ] || install_server
[ "$CLIENT" = 0 ] || install_client
