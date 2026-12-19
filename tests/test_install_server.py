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

    def run_script(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        environment = {"HOME": str(self.home), "PATH": f"{self.stubs}:{os.environ['PATH']}",
                       "STUB_CALLS": str(self.calls), **env}
        return subprocess.run([str(self.clone / script), *args], env=environment, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def install(self, **env: str) -> subprocess.CompletedProcess:
        done = self.run_script("install.sh", "server", **env)
        self.assertEqual(0, done.returncode, done.stderr)
        return done

    def uninstall(self, **env: str) -> subprocess.CompletedProcess:
        done = self.run_script("uninstall.sh", "server", **env)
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
        self.assertIn("systemctl --user enable --now tts-server.service", self.calls_log())
        service = self.home / ".local" / "bin" / "tts-server-service"
        self.assertEqual(self.clone / "server" / "systemd" / "tts-server-service", Path(os.readlink(service)))

    def test_env_is_made_from_example_only_when_missing(self) -> None:
        env = self.clone / "server" / ".env"
        self.install()
        self.assertEqual((self.clone / "server" / ".env.example").read_text(), env.read_text())
        env.write_text("TTS_SERVER_PORT=9999\n")
        self.install()
        self.assertEqual("TTS_SERVER_PORT=9999\n", env.read_text())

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

    def test_uninstall_without_installed_service_does_not_disable_it(self) -> None:
        self.uninstall(STUB_UNIT_MISSING="1")
        self.assertEqual(["systemctl --user cat tts-server.service"], self.calls_log())

    def test_uninstall_leaves_player_hooks_of_client_role(self) -> None:
        self.write_settings({"hooks": {"Stop": [{"matcher": "*", "hooks": [
            {"type": "command", "command": "/h/tts-player-hook stop"}]}]}})
        self.uninstall()
        self.assertEqual(["/h/tts-player-hook stop"], commands(self.read_settings(), "Stop"))

    def test_uninstall_refuses_client_flags_for_server(self) -> None:
        done = self.run_script("uninstall.sh", "server", "--purge")
        self.assertEqual(1, done.returncode)
        self.assertIn("--purge", done.stderr)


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
