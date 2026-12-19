#!/usr/bin/env bash
#
# uninstall.sh — удаление TTS Player, установленного install.sh (Linux и macOS).
#
# Запуск из клона репозитория: ./uninstall.sh [server] [--purge] [--claude-tts]
#
#  1. хуки плеера (tts-player-hook) убираются из ~/.claude/settings.json (копия — settings.json.bak-<дата>);
#     чужие хуки остаются;
#  2. из ~/.claude-tts/config.json убирается player_command плеера: демон снова играет звук сам;
#  3. запущенный плеер останавливается, запущенный демон перезапускается без плеера;
#  4. ссылки ~/.local/bin/tts-player, tts-player-hook и плагин OpenCode
#     (~/.config/opencode/plugins/tts-player) убираются, если ведут в этот клон;
#  5. файл .python клона убирается.
#
#  --purge       ещё настройки плеера ($XDG_CONFIG_HOME/tts-player, без него ~/.config/tts-player)
#                и его каталоги состояния сеанса ($XDG_RUNTIME_DIR/tts-player, tts-player-opencode);
#  --claude-tts  ещё claude-tts целиком: демон останавливается, claude-tts-install --uninstall,
#                uv tool uninstall claude-code-tts (и piper-tts, если стоит через uv),
#                каталог ~/.claude-tts (настройки, голоса, модель Supertonic).
#
# Не удаляются: системные пакеты (GTK, GStreamer, ffmpeg — ими пользуются и другие программы), uv
# и сам клон репозитория — его каталог скрипт называет в конце.
# Повторный запуск безопасен: убранное он пропускает.
#
# Роль server (./uninstall.sh server) снимает то, что поставил install.sh server, вместо шагов 1–5 (--claude-tts с ней —
# ошибка): хуки claude-code-hook убираются из settings.json, сервис tts-server останавливается и снимается
# (systemctl --user disable --now), убираются ссылки ~/.local/bin/tts-server-service и плагин OpenCode. С --purge —
# ещё server/.env и bin/.env хука. Данные сервера и образ Docker остаются.

set -euo pipefail

BIN_DIR="$HOME/.local/bin"
OPENCODE_PLUGIN="$HOME/.config/opencode/plugins/tts-player"

step() { printf '\n==> %s\n' "$*"; }
fail() { printf 'uninstall.sh: %s\n' "$*" >&2; exit 1; }

PURGE=0
CLAUDE_TTS=0
ROLE=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        server) ROLE=server; shift ;;
        --purge) PURGE=1; shift ;;
        --claude-tts) CLAUDE_TTS=1; shift ;;
        -h | --help) sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "неизвестный аргумент: $1 (см. --help)" ;;
    esac
done

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# Python, найденный install.sh; без файла — python3 из PATH (модулям хватает стандартной библиотеки).
PYTHON="$(cat "$REPO/.python" 2> /dev/null || true)"
PYTHON="${PYTHON:-python3}"
export PATH="$BIN_DIR:$PATH"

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

runtime_root() {
    PYTHONPATH="$REPO" "$PYTHON" -c 'from tts_player.runtime_dir import runtime_dir
print(runtime_dir() or "")'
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

daemon_running() {
    [ -f "$HOME/.claude-tts/daemon.pid" ] && kill -0 "$(cat "$HOME/.claude-tts/daemon.pid")" 2> /dev/null
}

if [ "$ROLE" = server ]; then
    [ "$CLAUDE_TTS" = 0 ] || fail "--claude-tts — не для роли server"

    step "Хуки Claude Code"
    player_module tts_player.claude_settings --remove claude-code-hook

    step "Сервис systemd tts-server"
    if systemctl --user cat tts-server.service > /dev/null 2>&1; then
        systemctl --user disable --now tts-server.service
        echo "сервис остановлен и снят"
    else
        echo "сервис не установлен"
    fi

    step "Ссылки"
    remove_link "$BIN_DIR/tts-server-service" "$REPO/server/systemd/tts-server-service"
    remove_link "$OPENCODE_PLUGIN" "$REPO/integrations/opencode/tts-player"

    kept="server/.env, bin/.env, данные сервера и образ Docker остались"
    if [ "$PURGE" = 1 ]; then
        step "Настройки сервера и адрес хука"
        for env in "$REPO/server/.env" "$REPO/bin/.env"; do
            if [ -e "$env" ]; then
                rm -f "$env"
                echo "$env убран"
            else
                echo "$env нет"
            fi
        done
        kept="данные сервера и образ Docker остались"
    fi

    printf '\nГотово. %s. Клон %s удалите сами: rm -rf %q\n' "$kept" "$REPO" "$REPO"
    exit 0
fi

# Хуки — первыми: новая сессия Claude Code уже не поднимет плеер, пока скрипт его останавливает.
step "Хуки Claude Code"
player_module tts_player.claude_settings --remove

step "Настройки claude-tts"
player_module tts_player.claude_tts_config --remove

step "Плеер"
pid="$(player_pid)"
if [ -n "$pid" ]; then
    kill "$pid"
    for _ in $(seq 20); do kill -0 "$pid" 2> /dev/null || break; sleep 0.25; done
    kill -0 "$pid" 2> /dev/null && fail "плеер (PID $pid) не остановился за 5 с"
    echo "плеер остановлен"
else
    echo "плеер не запущен"
fi

step "Демон claude-tts"
if ! daemon_running; then
    echo "демон не запущен"
elif [ "$CLAUDE_TTS" = 1 ]; then
    claude-tts daemon stop < /dev/null > /dev/null 2>&1 || fail "демон не остановился: claude-tts daemon stop"
    echo "демон остановлен"
else
    # потоки вывода демона — не в канал скрипта, как в install.sh
    claude-tts daemon restart < /dev/null > "$HOME/.claude-tts/daemon-restart.log" 2>&1
    echo "демон перезапущен без плеера"
fi

step "Ссылки"
remove_link "$BIN_DIR/tts-player" "$REPO/bin/tts-player"
remove_link "$BIN_DIR/tts-player-hook" "$REPO/bin/tts-player-hook"
remove_link "$OPENCODE_PLUGIN" "$REPO/integrations/opencode/tts-player"

step "Файл .python"
if [ -f "$REPO/.python" ]; then
    rm -f "$REPO/.python"
    echo "$REPO/.python убран"
else
    echo "$REPO/.python нет"
fi

if [ "$PURGE" = 1 ]; then
    step "Настройки и состояние плеера"
    dirs=("${XDG_CONFIG_HOME:-$HOME/.config}/tts-player")
    runtime="$(runtime_root)"
    [ -z "$runtime" ] || dirs+=("$runtime/tts-player" "$runtime/tts-player-opencode")
    for dir in "${dirs[@]}"; do
        if [ -e "$dir" ]; then
            rm -rf "$dir"
            echo "$dir убран"
        else
            echo "$dir нет"
        fi
    done
fi

if [ "$CLAUDE_TTS" = 1 ]; then
    step "claude-tts"
    if command -v claude-tts-install > /dev/null; then
        claude-tts-install --uninstall
    else
        echo "claude-tts-install нет"
    fi
    if command -v uv > /dev/null; then
        for tool in claude-code-tts piper-tts; do
            if uv tool list 2> /dev/null | grep -q "^$tool "; then
                uv tool uninstall "$tool"
            fi
        done
    fi
    if [ -e "$HOME/.claude-tts" ]; then
        rm -rf "$HOME/.claude-tts"
        echo "$HOME/.claude-tts убран"
    fi
fi

printf '\nГотово. Открытые сессии Claude Code перестанут звать плеер после перезапуска.\n'
if [ "$CLAUDE_TTS" = 0 ] && command -v claude-tts > /dev/null; then
    printf 'claude-tts оставлен: озвучки в Claude Code нет, пока его хуки не вписаны снова (claude-tts-install --upgrade).\n'
fi
printf 'Остались системные пакеты, uv и клон %s — удалите его сами: rm -rf %q\n' "$REPO" "$REPO"
