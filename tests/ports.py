"""Свободный порт для тестов: его никто не слушает — «сервер не запущен» или адрес для своего процесса."""
import socket


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
