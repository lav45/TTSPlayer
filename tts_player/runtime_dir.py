"""Каталоги плеера: на время сеанса (runtime_dir) и постоянные (state_home, cache_home), и пути в
них, которые делят разные процессы.

runtime_dir — Linux: $XDG_RUNTIME_DIR (/run/user/<uid>). В macOS этой переменной нет: там $TMPDIR —
личный каталог пользователя (/var/folders/…), который тоже чистит перезагрузка. Там — только то, что
живёт с процессом: замок экземпляра, журнал, свой текст. state_home — $XDG_STATE_HOME (иначе
~/.local/state): сессии, сообщения, курсоры серверов, прослушанное; cache_home — $XDG_CACHE_HOME
(иначе ~/.cache): озвучка (store/). Плеер кладёт всё в подкаталог APP_DIR. Только стандартная
библиотека: модуль импортируют хук и приёмник звука, которые зовут на каждом событии.
"""
import os
import platform
from collections.abc import Mapping
from pathlib import Path

APP_DIR = "tts-player"
MISSING = "XDG_RUNTIME_DIR не задан"


def runtime_dir(environ: Mapping[str, str] = os.environ, system: str | None = None) -> Path | None:
    """$XDG_RUNTIME_DIR; без него на macOS — $TMPDIR; иначе None (сообщение — MISSING)."""
    runtime = environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime)
    if (system or platform.system()) == "Darwin" and environ.get("TMPDIR"):
        return Path(environ["TMPDIR"])
    return None


def state_home(environ: Mapping[str, str] = os.environ) -> Path:
    """$XDG_STATE_HOME, если задан и не пуст, иначе HOME/.local/state."""
    return _xdg_home(environ, "XDG_STATE_HOME", ".local/state")


def cache_home(environ: Mapping[str, str] = os.environ) -> Path:
    """$XDG_CACHE_HOME, если задан и не пуст, иначе HOME/.cache."""
    return _xdg_home(environ, "XDG_CACHE_HOME", ".cache")


def _xdg_home(environ: Mapping[str, str], variable: str, fallback: str) -> Path:
    base = environ.get(variable)
    if base:
        return Path(base)
    home = environ.get("HOME")
    return (Path(home) if home else Path.home()) / fallback


def player_log_path(runtime: Path) -> Path:
    """Вывод плеера: дописывают запуск из хука и плеер, ушедший в фон из терминала."""
    return runtime / APP_DIR / "player.log"
