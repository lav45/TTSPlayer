"""Общее тестов install.sh и uninstall.sh: копия клона во временном HOME и заглушки команд на PATH.

Скрипты запускаются подпроцессом из копии клона (файлы `git ls-files` рабочего дерева) во временном HOME; системные
команды — заглушки, которые пишут свои вызовы в calls.log. Окружение скрипта — только HOME, PATH и STUB_CALLS (и то,
что передал тест): без XDG_RUNTIME_DIR скрипт не видит запущенный плеер. Настоящие settings.json, ~/.config/opencode,
юниты systemd, пакеты и папка голосов не задеваются."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STUB = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$STUB_CALLS"
"""
SYSTEMCTL_STUB = STUB + """
# `systemctl --user cat` — сервис установлен, если не задана STUB_UNIT_MISSING
[ "${STUB_UNIT_MISSING-}" = 1 ] && [ "$2" = cat ] && exit 1
exit 0
"""
UNAME_STUB = """#!/usr/bin/env bash
echo Darwin
"""


class InstallScriptCase(unittest.TestCase):
    """Копия клона, временный HOME и заглушки docker и systemctl; add_stub добавляет другие."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="install-script-test-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.clone = self.root / "clone"
        self.home = self.root / "home"
        self.home.mkdir()
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        self.calls = self.root / "calls.log"
        self.make_clone()
        for name, text in (("docker", STUB), ("systemctl", SYSTEMCTL_STUB)):
            self.add_stub(name, text)
        self.settings = self.home / ".claude" / "settings.json"

    def make_clone(self) -> None:
        """Файлы клона — те, что в git; неотслеживаемые (.env, .python, __pycache__) в копию не попадают."""
        listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, text=True,
                                check=True).stdout
        for relative in filter(None, listed.split("\0")):
            source, target = REPO / relative, self.clone / relative
            if not source.is_file():  # удалён в рабочем дереве, но ещё в индексе
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    def add_stub(self, name: str, text: str) -> None:
        stub = self.stubs / name
        stub.write_text(text)
        stub.chmod(0o755)

    def path_without(self, *names: str) -> str:
        """PATH без команд names: каталог со ссылками на все остальные команды PATH теста (первые по порядку)."""
        directory = self.root / "path-without"
        directory.mkdir()
        for entry in (self.stubs, *os.environ["PATH"].split(os.pathsep)):
            if not os.path.isdir(entry):
                continue
            for command in os.scandir(entry):
                link = directory / command.name
                if command.name not in names and not link.exists() and not link.is_symlink():
                    link.symlink_to(command.path)
        return str(directory)

    def run_script(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        environment = {"HOME": str(self.home), "PATH": f"{self.stubs}:{os.environ['PATH']}",
                       "STUB_CALLS": str(self.calls), **env}
        return subprocess.run([str(self.clone / script), *args], env=environment, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def calls_log(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def write_settings(self, settings: dict) -> None:
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps(settings))

    def read_settings(self) -> dict:
        return json.loads(self.settings.read_text())


def commands(settings: dict, event: str) -> list[str]:
    return [h["command"] for e in settings["hooks"].get(event, []) for h in e["hooks"]]
