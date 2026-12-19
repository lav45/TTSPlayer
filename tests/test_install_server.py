"""install.sh server и uninstall.sh server: хуки claude-code-hook, сервис systemd, плагин OpenCode.

Скрипты запускаются подпроцессом из копии клона во временном HOME; docker и systemctl — заглушки на PATH,
которые пишут свои вызовы в calls.log. Настоящие settings.json, ~/.config/opencode и юниты systemd не задеваются."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EVENTS = ["SessionStart", "SessionEnd", "Stop", "PostToolUse", "PreToolUse", "UserPromptSubmit"]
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


def commands(settings: dict, event: str) -> list[str]:
    return [h["command"] for e in settings["hooks"].get(event, []) for h in e["hooks"]]


class InstallServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="install-server-test-"))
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
        self.hook = self.clone / "bin" / "claude-code-hook"

    def make_clone(self) -> None:
        for relative in ("install.sh", "uninstall.sh", "bin/claude-code-hook", "tts_player",
                         "server/.env.example", "server/systemd", "integrations/opencode"):
            source, target = REPO / relative, self.clone / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
            else:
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

    def install(self, **env: str) -> subprocess.CompletedProcess:
        done = self.run_script("install.sh", "server", **env)
        self.assertEqual(0, done.returncode, done.stderr)
        return done

    def uninstall(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        done = self.run_script("uninstall.sh", "server", *args, **env)
        self.assertEqual(0, done.returncode, done.stderr)
        return done

    def calls_log(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def write_settings(self, settings: dict) -> None:
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps(settings))

    def read_settings(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_writes_six_server_hooks_and_keeps_foreign_ones(self) -> None:
        self.write_settings({"model": "opus", "hooks": {
            "Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "notify-send done"},
                                                 {"type": "command", "command": "/old/tts-player-hook stop"}]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "rtk hook claude"}]}]}})
        self.install()
        settings = self.read_settings()
        self.assertEqual("opus", settings["model"])
        arguments = ["start", "end", "stop", "post-tool-use", "pre-tool-use", "prompt"]
        own = {event: f"{self.hook} {argument}" for event, argument in zip(EVENTS, arguments)}
        for event, command in own.items():
            self.assertIn(command, commands(settings, event), event)
        self.assertEqual(["notify-send done", own["Stop"]], commands(settings, "Stop"))
        self.assertEqual(["rtk hook claude", own["PreToolUse"]], commands(settings, "PreToolUse"))
        self.assertNotIn("tts-player-hook", self.settings.read_text())

    def test_second_install_does_not_duplicate_hooks(self) -> None:
        self.install()
        once = self.read_settings()
        self.install()
        self.assertEqual(once, self.read_settings())

    def test_service_is_linked_and_enabled(self) -> None:
        self.install()
        self.assertIn(f"systemctl --user link {self.clone}/server/systemd/tts-server.service", self.calls_log())
        self.assertIn("systemctl --user enable tts-server.service", self.calls_log())
        service = self.home / ".local" / "bin" / "tts-server-service"
        self.assertEqual(self.clone / "server" / "systemd" / "tts-server-service", Path(os.readlink(service)))

    def test_every_install_builds_image_then_restarts_service(self) -> None:
        """Обновление: запущенный сервис получает новый код — образ собирается заново, сервис перезапускается."""
        for _ in range(2):
            self.install()
            calls = self.calls_log()
            self.calls.unlink()
            build = calls.index("docker compose build")
            self.assertLess(build, calls.index("systemctl --user restart tts-server.service"))

    def test_env_is_made_from_example_only_when_missing(self) -> None:
        env = self.clone / "server" / ".env"
        self.install()
        self.assertEqual((self.clone / "server" / ".env.example").read_text(), env.read_text())
        env.write_text("TTS_SERVER_PORT=9999\n")
        self.install()
        self.assertEqual("TTS_SERVER_PORT=9999\n", env.read_text())

    def test_hook_env_gets_server_address_from_server_env(self) -> None:
        """Хук берёт адрес из bin/.env: порт и адрес сервера на хосте — из server/.env; 0.0.0.0 — все адреса хоста,
        хук идёт на 127.0.0.1."""
        server_env, hook_env = self.clone / "server" / ".env", self.clone / "bin" / ".env"
        cases = [(None, "http://127.0.0.1:8737"),
                 ("TTS_SERVER_PORT=9999\n", "http://127.0.0.1:9999"),
                 ("# адрес\nTTS_SERVER_HOST=0.0.0.0\nTTS_SERVER_PORT=9000\n", "http://127.0.0.1:9000"),
                 ("TTS_SERVER_HOST=192.168.5.5\n", "http://192.168.5.5:8737")]
        for text, url in cases:
            with self.subTest(env=text):
                server_env.unlink(missing_ok=True)
                hook_env.unlink(missing_ok=True)
                if text is not None:
                    server_env.write_text(text)
                self.install()
                self.assertEqual(f"TTS_SERVER_URL={url}\n", hook_env.read_text())

    def test_existing_hook_env_stays(self) -> None:
        hook_env = self.clone / "bin" / ".env"
        hook_env.write_text("TTS_SERVER_URL=http://10.0.0.1:1\n")
        self.install()
        self.assertEqual("TTS_SERVER_URL=http://10.0.0.1:1\n", hook_env.read_text())

    def test_opencode_plugin_is_linked_and_foreign_plugin_stays(self) -> None:
        self.install()
        plugin = self.home / ".config" / "opencode" / "plugins" / "tts-player"
        self.assertEqual(self.clone / "integrations" / "opencode" / "tts-player", Path(os.readlink(plugin)))
        plugin.unlink()
        plugin.mkdir()
        (plugin / "mine.ts").write_text("x")
        done = self.install()
        self.assertTrue((plugin / "mine.ts").exists())
        self.assertFalse(plugin.is_symlink())
        self.assertIn("не ссылка", done.stdout)

    def test_refused_on_macos_and_writes_nothing(self) -> None:
        self.add_stub("uname", UNAME_STUB)
        done = self.run_script("install.sh", "server")
        self.assertEqual(1, done.returncode)
        self.assertIn("Linux", done.stderr)
        self.assertFalse(self.settings.exists())
        self.assertEqual([], self.calls_log())

    def test_refused_without_docker_or_systemctl_and_writes_nothing(self) -> None:
        for command in ("docker", "systemctl"):
            with self.subTest(command=command):
                done = self.run_script("install.sh", "server", PATH=self.path_without(command))
                shutil.rmtree(self.root / "path-without")
                self.assertEqual(1, done.returncode)
                self.assertIn(f"нет {command}", done.stderr)
                self.assertFalse(self.settings.exists())
                self.assertFalse((self.clone / "server" / ".env").exists())
                self.assertEqual([], self.calls_log())

    def test_claude_tts_source_is_refused_for_server(self) -> None:
        done = self.run_script("install.sh", "server", "--claude-tts-source", "git+https://example.invalid/x")
        self.assertEqual(1, done.returncode)
        self.assertIn("--claude-tts-source", done.stderr)
        self.assertFalse(self.settings.exists())
        self.assertEqual([], self.calls_log())

    def test_unknown_role_is_refused(self) -> None:
        done = self.run_script("install.sh", "bogus")
        self.assertEqual(1, done.returncode)
        self.assertIn("bogus", done.stderr)

    def test_uninstall_removes_server_hooks_and_service_but_keeps_foreign_hooks(self) -> None:
        self.write_settings({"hooks": {"Stop": [{"matcher": "*", "hooks": [
            {"type": "command", "command": "notify-send done"}]}]}})
        self.install()
        self.uninstall()
        self.assertEqual({"hooks": {"Stop": [{"matcher": "*", "hooks": [
            {"type": "command", "command": "notify-send done"}]}]}}, self.read_settings())
        self.assertIn("systemctl --user disable --now tts-server.service", self.calls_log())
        self.assertFalse((self.home / ".local" / "bin" / "tts-server-service").is_symlink())
        self.assertFalse((self.home / ".config" / "opencode" / "plugins" / "tts-player").is_symlink())
        self.assertTrue((self.clone / "server" / ".env").exists(), "настройки сервера остаются")
        self.assertTrue((self.clone / "bin" / ".env").exists(), "адрес хука остаётся")

    def test_uninstall_purge_removes_server_and_hook_env(self) -> None:
        self.install()
        self.uninstall("--purge")
        self.assertFalse((self.clone / "server" / ".env").exists())
        self.assertFalse((self.clone / "bin" / ".env").exists())
        self.assertIn("systemctl --user disable --now tts-server.service", self.calls_log())

    def test_uninstall_without_installed_service_does_not_disable_it(self) -> None:
        self.uninstall(STUB_UNIT_MISSING="1")
        self.assertEqual(["systemctl --user cat tts-server.service"], self.calls_log())

    def test_uninstall_leaves_player_hooks_of_client_role(self) -> None:
        self.write_settings({"hooks": {"Stop": [{"matcher": "*", "hooks": [
            {"type": "command", "command": "/h/tts-player-hook stop"}]}]}})
        self.uninstall()
        self.assertEqual(["/h/tts-player-hook stop"], commands(self.read_settings(), "Stop"))

    def test_uninstall_refuses_claude_tts_flag_for_server(self) -> None:
        done = self.run_script("uninstall.sh", "server", "--claude-tts")
        self.assertEqual(1, done.returncode)
        self.assertIn("--claude-tts", done.stderr)


class ComposeTranscriptVolumeTest(unittest.TestCase):
    """Сервер читает transcript Claude Code по тому же абсолютному пути, что и хозяин, только на чтение."""

    def projects_volume(self, **env: str) -> dict:
        with tempfile.TemporaryDirectory() as home:
            environment = {"HOME": home, "PATH": os.environ["PATH"], **env}
            done = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=REPO / "server",
                                  env=environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, done.returncode, done.stderr)
        volumes = json.loads(done.stdout)["services"]["tts-server"]["volumes"]
        [volume] = [v for v in volumes if v["target"].endswith("/projects")]
        return volume

    @unittest.skipUnless(shutil.which("docker"), "нет docker: compose config недоступен")
    def test_default_path_is_claude_projects_of_home(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            volume = self.projects_volume(HOME=home)
        self.assertEqual({"source": f"{home}/.claude/projects", "target": f"{home}/.claude/projects"},
                         {key: volume[key] for key in ("source", "target")})
        self.assertTrue(volume["read_only"])

    @unittest.skipUnless(shutil.which("docker"), "нет docker: compose config недоступен")
    def test_claude_projects_dir_overrides_both_sides(self) -> None:
        volume = self.projects_volume(CLAUDE_PROJECTS_DIR="/srv/claude/projects")
        self.assertEqual(("/srv/claude/projects", "/srv/claude/projects", True),
                         (volume["source"], volume["target"], volume["read_only"]))


if __name__ == "__main__":
    unittest.main()
