#!/usr/bin/env bash
#
# uninstall.sh — снимает роли, поставленные install.sh: client — Linux и macOS, server — только Linux.
#
# Запуск из клона репозитория: ./uninstall.sh <роль>… [--purge] — роли server и client, можно обе. Без роли — ошибка с
# подсказкой ролей.
#
# Роль server: хуки claude-code-hook убираются из ~/.claude/settings.json (копия — settings.json.bak-<дата>; чужие хуки
# остаются), сервис tts-server останавливается и снимается (systemctl --user disable --now), убираются ссылки
# ~/.local/bin/tts-server-service и плагин OpenCode (~/.config/opencode/plugins/tts-player), если ведут в этот клон.
# С --purge — ещё server/.env и bin/.env хука. Данные сервера и образ Docker остаются.
#
# Роль client: хуки прежнего плеера (tts-player-hook) убираются из settings.json, запущенный плеер останавливается,
# сервис tts-service останавливается и снимается (macOS: контейнер под Docker Desktop — docker compose down),
# убираются ссылки ~/.local/bin/tts-player, tts-service-service и tts-player-hook (если ведут в этот клон) и файл
# .python клона. С --purge — ещё настройки плеера ($XDG_CONFIG_HOME/tts-player, без него ~/.config/tts-player), его
# состояние ($XDG_STATE_HOME/tts-player, без него ~/.local/state/tts-player), озвучка ($XDG_CACHE_HOME/tts-player, без
# него ~/.cache/tts-player), каталоги сеанса ($XDG_RUNTIME_DIR/tts-player, tts-player-opencode), папка голосов
# (TTS_VOICES_DIR из tts/.env, без него ~/.local/share/tts/voices) и tts/.env. Образ Docker TTS сервиса остаётся.
#
# Не удаляются: системные пакеты (GTK, GStreamer — ими пользуются и другие программы) и сам клон репозитория — его
# каталог скрипт называет в конце. Повторный запуск безопасен: убранное он пропускает.

set -euo pipefail

BIN_DIR="$HOME/.local/bin"
OPENCODE_PLUGIN="$HOME/.config/opencode/plugins/tts-player"

step() { printf '\n==> %s\n' "$*"; }
fail() { printf 'uninstall.sh: %s\n' "$*" >&2; exit 1; }

PURGE=0
SERVER=0
CLIENT=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        server) SERVER=1; shift ;;
        client) CLIENT=1; shift ;;
        --purge) PURGE=1; shift ;;
        -h | --help) sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "неизвестный аргумент: $1 (см. --help)" ;;
    esac
done

OS="$(uname -s)"
[ "$SERVER" = 1 ] || [ "$CLIENT" = 1 ] ||
    fail "укажите роль: server (сервер, хуки Claude Code, плагин OpenCode), client (плеер и TTS сервис)" \
        "или обе — ./uninstall.sh server client"

[ "$OS" = Linux ] || [ "$SERVER" = 0 ] || fail "роль server — только Linux: её сервис ставится в systemd"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# Python, найденный install.sh; без файла — python3 из PATH (модулям хватает стандартной библиотеки).
PYTHON="$(cat "$REPO/.python" 2> /dev/null || true)"
PYTHON="${PYTHON:-python3}"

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

# Каталоги данных плеера: настройки, состояние, озвучка и каталоги сеанса (если он есть).
player_dirs() {
    PYTHONPATH="$REPO" "$PYTHON" -c 'import os
from tts_player.player_settings import PlayerSettings
from tts_player.runtime_dir import APP_DIR, cache_home, runtime_dir, state_home
print(PlayerSettings.default_path(os.environ).parent)
print(state_home() / APP_DIR)
print(cache_home() / APP_DIR)
runtime = runtime_dir()
if runtime is not None:
    print(runtime / APP_DIR)
    print(runtime / "tts-player-opencode")'
}

# Значение ключа $2 в файле .env $1 (последнее), без исполнения; нет файла или ключа — пусто (как в install.sh).
env_value() {
    local line value=""
    [ -f "$1" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            "$2"=?*) value="${line#"$2"=}" ;;
        esac
    done < "$1"
    printf '%s' "$value"
}

# Папка голосов на хосте по tts/.env ($1): TTS_VOICES_DIR, без него — как в volumes tts/compose.yaml (как в install.sh).
voices_dir() {
    local dir
    dir="$(env_value "$1" TTS_VOICES_DIR)"
    printf '%s\n' "${dir:-${XDG_DATA_HOME:-$HOME/.local/share}/tts/voices}"
}

# Ссылка $1 убирается, если ведёт в $2 (этот клон); чужой файл остаётся.
remove_link() {
    if [ ! -L "$1" ]; then
        [ -e "$1" ] && echo "$1 — не ссылка, оставлен" || echo "$1 нет"
        return 0
    fi
    if [ "$(readlink "$1")" = "$2" ]; then
        rm -f "$1"
        echo "$1 убран"
    else
        echo "$1 ведёт в $(readlink "$1"), а не в этот клон — оставлен"
    fi
}

# Файл или каталог $1 убирается, если он есть.
remove_path() {
    if [ -e "$1" ]; then
        rm -rf "$1"
        echo "$1 убран"
    else
        echo "$1 нет"
    fi
}

# Сервис systemd $1 останавливается и снимается, если systemd его видит.
remove_unit() {
    step "Сервис systemd $1"
    if systemctl --user cat "$1.service" > /dev/null 2>&1; then
        systemctl --user disable --now "$1.service"
        echo "сервис остановлен и снят"
    else
        echo "сервис не установлен"
    fi
}

uninstall_server() {
    step "Хуки Claude Code"
    player_module tts_player.claude_settings --remove claude-code-hook

    remove_unit tts-server

    step "Ссылки сервера"
    remove_link "$BIN_DIR/tts-server-service" "$REPO/server/systemd/tts-server-service"
    remove_link "$OPENCODE_PLUGIN" "$REPO/integrations/opencode/tts-player"

    if [ "$PURGE" = 1 ]; then
        step "Настройки сервера и адрес хука"
        remove_path "$REPO/server/.env"
        remove_path "$REPO/bin/.env"
        echo "Остались данные сервера и образ Docker tts-server."
    else
        echo "Остались server/.env, bin/.env, данные сервера и образ Docker tts-server."
    fi
}

uninstall_client() {
    step "Прежние хуки плеера"
    player_module tts_player.claude_settings --remove

    step "Плеер"
    local pid
    pid="$(player_pid)"
    if [ -n "$pid" ]; then
        kill "$pid"
        for _ in $(seq 20); do kill -0 "$pid" 2> /dev/null || break; sleep 0.25; done
        kill -0 "$pid" 2> /dev/null && fail "плеер (PID $pid) не остановился за 5 с"
        echo "плеер остановлен"
    else
        echo "плеер не запущен"
    fi

    if [ "$OS" = Darwin ]; then
        step "Контейнер tts-service под Docker Desktop"
        (cd "$REPO/tts" && docker compose -f compose.yaml -f compose.macos.yaml down)
    else
        remove_unit tts-service
    fi

    step "Ссылки плеера"
    remove_link "$BIN_DIR/tts-player" "$REPO/bin/tts-player"
    remove_link "$BIN_DIR/tts-service-service" "$REPO/tts/systemd/tts-service-service"
    remove_link "$BIN_DIR/tts-player-hook" "$REPO/bin/tts-player-hook"

    if [ "$PURGE" = 1 ]; then
        step "Данные плеера, папка голосов и настройки TTS сервиса"
        local dir
        while IFS= read -r dir; do
            remove_path "$dir"
        done < <(player_dirs)
        remove_path "$(voices_dir "$REPO/tts/.env")"
        remove_path "$REPO/tts/.env"
    fi

    step "Файл .python"
    remove_path "$REPO/.python"

    if [ "$PURGE" = 1 ]; then
        echo "Остался образ Docker tts-service."
    else
        echo "Остались настройки и данные плеера, папка голосов, tts/.env и образ Docker tts-service."
    fi
}

[ "$SERVER" = 0 ] || uninstall_server
[ "$CLIENT" = 0 ] || uninstall_client

printf '\nГотово. Системные пакеты и клон %s остались — клон удалите сами: rm -rf %q\n' "$REPO" "$REPO"
