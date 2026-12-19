#!/usr/bin/env bash
#
# install.sh — установка и обновление TTS Player на Linux (apt) и macOS (Homebrew).
#
# Запуск из клона репозитория: ./install.sh [server] [--claude-tts-source <источник uv>]
# Без клона — из канала:
#   curl -fsSL https://raw.githubusercontent.com/lav45/TTSReader/master/install.sh | bash
#   curl -fsSL …/install.sh | bash -s -- [--dir <каталог>] [--claude-tts-source <источник uv>]
# Тогда скрипт клонирует репозиторий в --dir (по умолчанию ~/.local/share/tts-player) или
# обновляет уже клонированный (git pull --ff-only) и запускает install.sh из клона.
# Повторный запуск — обновление: каждый шаг сначала смотрит, сделан ли он.
#
#  1. системные пакеты: GTK 3, GStreamer, PyGObject, ffmpeg;
#  2. Python с PyGObject — его путь пишется в .python репозитория (читают bin/tts-player*);
#  3. uv и claude-tts из форка (по умолчанию CLAUDE_TTS_SOURCE ниже);
#  4. на чистой машине — штатный установщик claude-tts (Piper, голос по умолчанию, config.json);
#     затем движок sherpa-onnx и модель Supertonic 3;
#  5. ~/.claude-tts/config.json: mode queue, player_command, персона Supertonic;
#  6. ссылки ~/.local/bin/tts-player и tts-player-hook;
#  7. хуки в ~/.claude/settings.json (копия — settings.json.bak-<дата>);
#  8. запущенные демон и плеер перезапускаются — с новым кодом.
#
# Сбой шага — сообщение и выход 1; сделанные шаги остаются, повторный запуск их пропустит.
#
# Роль server (./install.sh server) — вместо шагов 1–8 ставит сервер на этой машине (только Linux; нет docker или
# systemctl — ошибка до первого шага; системные пакеты плеера не ставятся; --claude-tts-source с ней — ошибка):
#  s1. server/.env из server/.env.example, если его нет;
#  s2. bin/.env хука, если его нет: TTS_SERVER_URL по адресу и порту на хосте из server/.env;
#  s3. образ сервера из текущего кода клона (tts-server-service build);
#  s4. ссылка ~/.local/bin/tts-server-service и сервис systemd tts-server (systemctl --user link, enable, restart:
#      запущенный сервис перезапускается на новом образе, остановленный — запускается);
#  s5. хуки ~/.claude/settings.json на bin/claude-code-hook <событие> (прежние хуки озвучки заменяются);
#  s6. плагин OpenCode: ссылка ~/.config/opencode/plugins/tts-player.

set -euo pipefail

CLAUDE_TTS_SOURCE="git+https://github.com/lav45/claude-code-tts@lav45"
SUPERTONIC_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/sherpa-onnx-supertonic-3-tts-int8-2026-05-11.tar.bz2"
SUPERTONIC_SHA256="82fa96f91c4ef8abaae3a14a3f4153facf88bed821d1f7331cec2700f432c427"
APT_PACKAGES=(python3-gi gir1.2-gtk-3.0 gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0
    gstreamer1.0-plugins-base gstreamer1.0-plugins-good ffmpeg pulseaudio-utils curl)
APT_OPTIONAL=(gir1.2-xapp-1.0)  # значок трея XApp; без него — Gtk.StatusIcon
BREW_PACKAGES=(pygobject3 gtk+3 gstreamer adwaita-icon-theme ffmpeg)

REPO_URL="https://github.com/lav45/TTSReader.git"
DEFAULT_DIR="$HOME/.local/share/tts-player"
ORIGINAL_PATH="$PATH"  # PATH пользователя: шаг uv дописывает в PATH скрипта ~/.local/bin
BIN_DIR="$HOME/.local/bin"
MODELS_DIR="$HOME/.claude-tts/sherpa-models"

step() { printf '\n==> %s\n' "$*"; }
fail() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

ARGS=("$@")
TARGET_DIR=""
ROLE=""
SOURCE_GIVEN=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        server) ROLE=server; shift ;;
        --claude-tts-source) [ "$#" -ge 2 ] || fail "--claude-tts-source без значения"
            CLAUDE_TTS_SOURCE="$2"; SOURCE_GIVEN=1; shift 2 ;;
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

[ "$ROLE" != server ] || [ "$SOURCE_GIVEN" = 0 ] || fail "--claude-tts-source — не для роли server: claude-tts она не ставит"

OS="$(uname -s)"
case "$OS" in
    Linux | Darwin) ;;
    *) fail "ОС $OS не поддерживается: только Linux и macOS" ;;
esac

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

sha256_of() {
    "$PYTHON" -c 'import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as f:
    for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())' "$1"
}

# Подоболочка: временный каталог убирает её же trap EXIT при любом исходе шага.
install_supertonic() (
    target="$MODELS_DIR/supertonic-3"
    if [ -f "$target/tts.json" ] && [ -f "$target/voice.bin" ]; then
        echo "модель уже в $target"
        exit 0
    fi
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    echo "скачиваю модель Supertonic 3 (~130 МБ)"
    curl -fL --progress-bar -o "$tmp/model.tar.bz2" "$SUPERTONIC_URL"
    [ "$(sha256_of "$tmp/model.tar.bz2")" = "$SUPERTONIC_SHA256" ] || fail "контрольная сумма модели не совпала"
    tar -xjf "$tmp/model.tar.bz2" -C "$tmp"
    mkdir -p "$MODELS_DIR"
    rm -rf "$target"
    mv "$tmp"/sherpa-onnx-supertonic-3-tts-int8-*/ "$target"
    echo "модель — в $target"
)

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

state_dir() {
    PYTHONPATH="$REPO" "$PYTHON" -c 'from tts_player.runtime_dir import APP_DIR, runtime_dir
print(runtime_dir() / APP_DIR)'
}

# Адрес сервера для хука по server/.env ($1): адрес и порт на хосте, TTS_SERVER_HOST и TTS_SERVER_PORT (нет ключа —
# значение по умолчанию из ports в server/compose.yaml); 0.0.0.0 — все адреса хоста, хук идёт на 127.0.0.1.
# Значения не исполняются.
server_url() {
    local host=127.0.0.1 port=8737 line
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            TTS_SERVER_HOST=?*) host="${line#TTS_SERVER_HOST=}" ;;
            TTS_SERVER_PORT=?*) port="${line#TTS_SERVER_PORT=}" ;;
        esac
    done < "$1"
    [ "$host" != 0.0.0.0 ] || host=127.0.0.1
    printf 'http://%s:%s\n' "$host" "$port"
}

# Роль server. Хуки пишет системный python3: модулям tts_player хватает стандартной библиотеки.
install_server() {
    [ "$OS" = Linux ] || fail "роль server — только Linux: сервис ставится в systemd"
    command -v docker > /dev/null || fail "роль server: нет docker — поставьте Docker с плагином compose и запустите снова"
    command -v systemctl > /dev/null || fail "роль server: нет systemctl — сервис ставится в systemd"
    local server="$REPO/server" plugin="$HOME/.config/opencode/plugins/tts-player" hook_env="$REPO/bin/.env"

    step "Настройки сервера"
    if [ -f "$server/.env" ]; then
        echo "$server/.env уже есть"
    else
        cp "$server/.env.example" "$server/.env"
        echo "$server/.env — из .env.example"
    fi

    step "Адрес сервера для хука"
    if [ -f "$hook_env" ]; then
        echo "$hook_env уже есть"
    else
        echo "TTS_SERVER_URL=$(server_url "$server/.env")" > "$hook_env"
        echo "$hook_env — $(cat "$hook_env")"
    fi

    step "Образ сервера"
    "$server/systemd/tts-server-service" build

    # restart, а не enable --now: запущенный сервис иначе остался бы на прежнем образе
    step "Сервис systemd tts-server"
    mkdir -p "$BIN_DIR"
    ln -sfn "$server/systemd/tts-server-service" "$BIN_DIR/tts-server-service"
    systemctl --user link "$server/systemd/tts-server.service"
    systemctl --user enable tts-server.service
    systemctl --user restart tts-server.service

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

if [ "$ROLE" = server ]; then
    install_server
    exit 0
fi

step "Системные пакеты"
if [ "$OS" = Darwin ]; then install_macos_packages; else install_linux_packages; fi

# Демон наследует PATH от Claude Code, то есть от терминала пользователя. Без ffmpeg в нём демон
# молча синтезирует Supertonic сразу на скорости персоны, без atempo, и концы слов смазываются.
command -v ffmpeg > /dev/null || fail "ffmpeg не установился"
if ! PATH="$ORIGINAL_PATH" command -v ffmpeg > /dev/null; then
    printf 'ВНИМАНИЕ: ffmpeg (%s) нет в PATH терминала: демон не замедлит Supertonic через atempo, концы слов будут смазаны.\n' \
        "$(command -v ffmpeg)"
fi

step "Python с PyGObject"
PYTHON="$(find_python)" || fail "не нашёл python3 3.10+ с PyGObject, GTK 3 и GStreamer (import gi не прошёл)"
echo "$PYTHON" > "$REPO/.python"
echo "$PYTHON — записан в $REPO/.python"

step "uv"
export PATH="$BIN_DIR:$PATH"
if ! command -v uv > /dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi
command -v uv > /dev/null || fail "uv не установился"
uv --version

step "claude-tts из $CLAUDE_TTS_SOURCE"
uv tool install --force "claude-code-tts @ $CLAUDE_TTS_SOURCE"
claude-tts --version

step "Установщик claude-tts"
if [ -f "$HOME/.claude-tts/config.json" ]; then
    echo "claude-tts уже настроен (~/.claude-tts/config.json есть)"
else
    claude-tts-install --install --yes --no-daemon-restart
fi
claude-tts-install --enable-sherpa --yes

step "Модель Supertonic 3"
install_supertonic

step "Ссылки в $BIN_DIR"
mkdir -p "$BIN_DIR"
ln -sfn "$REPO/bin/tts-player" "$BIN_DIR/tts-player"
ln -sfn "$REPO/bin/tts-player-hook" "$BIN_DIR/tts-player-hook"
echo "$BIN_DIR/tts-player, $BIN_DIR/tts-player-hook"

step "Настройки claude-tts"
player_module tts_player.claude_tts_config "$BIN_DIR/tts-player"

step "Хуки Claude Code"
player_module tts_player.claude_settings "$BIN_DIR/tts-player-hook"

step "Перезапуск запущенных демона и плеера"
if [ -f "$HOME/.claude-tts/daemon.pid" ] && kill -0 "$(cat "$HOME/.claude-tts/daemon.pid")" 2> /dev/null; then
    # демон уходит в фон с потоками вывода команды: в канал install.sh они попасть не должны,
    # иначе тот, кто читает вывод скрипта, ждёт конца канала, пока жив демон
    claude-tts daemon restart < /dev/null > "$HOME/.claude-tts/daemon-restart.log" 2>&1
    tail -n 2 "$HOME/.claude-tts/daemon-restart.log"
else
    echo "демон не запущен — его поднимет хук SessionStart"
fi
pid="$(player_pid)"
if [ -n "$pid" ]; then
    kill "$pid"
    for _ in $(seq 20); do kill -0 "$pid" 2> /dev/null || break; sleep 0.25; done
    nohup "$BIN_DIR/tts-player" --tray < /dev/null >> "$(state_dir)/player.log" 2>&1 &
    echo "плеер перезапущен"
else
    echo "плеер не запущен — его поднимет хук SessionStart"
fi

if [[ ":$ORIGINAL_PATH:" != *":$BIN_DIR:"* ]]; then
    printf '\nВНИМАНИЕ: %s нет в PATH, а хуки зовут claude-tts оттуда. Выполните `uv tool update-shell`\nи перезапустите терминал и Claude Code.\n' "$BIN_DIR"
fi

printf '\nГотово. Новые сессии Claude Code попадут в плеер сами; уже открытые — после перезапуска.\n'
