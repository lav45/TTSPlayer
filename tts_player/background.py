"""Запуск из терминала в фоне: `tts-player` отпускает терминал, плеер работает дальше.

detach() делит процесс надвое. Потомок уходит в новую сессию процессов (setsid): Ctrl+C и
закрытие терминала до него не доходят; stdin — /dev/null. До готовности (Background.ready) его
stdout и stderr — ещё терминал: сообщение «уже запущен», ошибка запуска или трассировка видны
там же, где запускали. Родитель ждёт: готовность — строка «работает в фоне» и выход 0; потомок
вышел раньше — выход с его кодом. После ready вывод потомка дописывается в журнал (player.log).
Только стандартная библиотека; звать до первого потока и до открытия окна (fork).
"""
import os
import sys
from pathlib import Path

READY = b"1"


class Background:
    """Потомок detach(): ready() переводит вывод в журнал и отпускает родителя."""

    def __init__(self, ready_fd: int, log: Path) -> None:
        self._ready_fd = ready_fd
        self._log = log

    def ready(self) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        self._log.parent.mkdir(parents=True, exist_ok=True)
        log_fd = os.open(self._log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(log_fd, 1)
        os.dup2(log_fd, 2)
        os.close(log_fd)
        os.write(self._ready_fd, READY)
        os.close(self._ready_fd)


def detach(log: Path) -> "Background | int":
    """В потомке — Background; в родителе — код выхода, когда потомок готов или вышел."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        os.setsid()
        null_fd = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null_fd, 0)
        os.close(null_fd)
        return Background(write_fd, log)
    os.close(write_fd)
    with os.fdopen(read_fd, "rb") as ready:
        signal = ready.read(len(READY))  # пусто — потомок вышел, не дойдя до ready()
    if signal == READY:
        print(f"tts-player работает в фоне (PID {pid}), вывод — {log}", file=sys.stderr)
        return 0
    _pid, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)
