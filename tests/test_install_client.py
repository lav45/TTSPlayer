"""install.sh client и uninstall.sh client: пакеты, Python, ссылка tts-player, TTS сервис, папка голосов, уборка
старого хука плеера.

Копия клона, временный HOME и заглушки — tests/install_scripts.py; здесь ещё заглушки пакетных менеджеров (dpkg говорит,
что пакета нет; sudo исполняет команду), curl (каталог TTS сервиса) и прежнего claude-tts — по их вызовам видно, что он
больше не ставится."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import shutil
import subprocess
from pathlib import Path

from tests.install_scripts import STUB, UNAME_STUB, InstallScriptCase

SUDO_STUB = STUB + 'exec "$@"\n'
DPKG_STUB = STUB + "exit 1\n"  # dpkg -s: пакета нет — ставится каждый
BREW_STUB = STUB + """
# brew list --formula: формулы нет — ставится каждая; brew --prefix — каталог без python3
[ "$1" = --prefix ] && echo /nonexistent-brew
[ "$1" = list ] && exit 1
exit 0
"""
CATALOG = ('[{"id": "sherpa-onnx-supertonic-tts-int8-2025-10-01", "bytes": 1, "installed": false},'
           ' {"id": "sherpa-onnx-supertonic-3-tts-int8-2026-05-11", "bytes": 2, "installed": false}]')
CURL_STUB = STUB + f"""
# STUB_CURL_FAIL=1 — TTS сервис не отвечает
[ "${{STUB_CURL_FAIL-}}" = 1 ] && exit 7
case "$*" in
    */voices/catalog*) echo '{CATALOG}' ;;
esac
exit 0
"""


class InstallClientTest(InstallScriptCase):
    def setUp(self) -> None:
        super().setUp()
        for name in ("apt-get", "apt-cache", "uv", "claude-tts", "claude-tts-install"):
            self.add_stub(name, STUB)
        self.add_stub("sudo", SUDO_STUB)
        self.add_stub("dpkg", DPKG_STUB)
        self.add_stub("curl", CURL_STUB)
        self.bin = self.home / ".local" / "bin"
        self.voices = self.home / ".local" / "share" / "tts" / "voices"

    def install(self, *roles: str, **env: str) -> subprocess.CompletedProcess:
        done = self.run_script("install.sh", *(roles or ("client",)), **env)
        self.assertEqual(0, done.returncode, done.stderr)
        return done

    def test_links_tts_player_and_removes_old_hook_link(self) -> None:
        self.bin.mkdir(parents=True)
        (self.bin / "tts-player-hook").symlink_to(self.clone / "bin" / "tts-player-hook")
        self.install()
        self.assertEqual(self.clone / "bin" / "tts-player", Path(os.readlink(self.bin / "tts-player")))
        self.assertFalse((self.bin / "tts-player-hook").is_symlink())

    def test_install_without_role_is_refused_with_roles_hint(self) -> None:
        done = self.run_script("install.sh")
        self.assertEqual(1, done.returncode)
        self.assertIn("server", done.stderr)
        self.assertIn("client", done.stderr)
        self.assertEqual([], self.calls_log())

    def test_installs_missing_player_packages_with_apt_get(self) -> None:
        self.install()
        [install] = [call for call in self.calls_log() if call.startswith("apt-get install")]
        packages = install.split()[3:]
        for package in ("python3-gi", "gir1.2-gtk-3.0", "gir1.2-gstreamer-1.0", "gstreamer1.0-plugins-good",
                        "pulseaudio-utils", "curl", "gir1.2-xapp-1.0"):
            self.assertIn(package, packages)
        self.assertNotIn("ffmpeg", packages, "ffmpeg был нужен демону claude-tts; скорость теперь у TTS сервиса")

    def test_writes_python_with_pygobject_to_clone(self) -> None:
        self.install()
        python = (self.clone / ".python").read_text().strip()
        found = subprocess.run([python, "-c", "import gi"], capture_output=True)
        self.assertEqual(0, found.returncode, python)

    def test_tts_env_is_made_from_example_only_when_missing(self) -> None:
        env = self.clone / "tts" / ".env"
        self.install()
        self.assertEqual((self.clone / "tts" / ".env.example").read_text(), env.read_text())
        env.write_text("TTS_SERVICE_PORT=9999\n")
        self.install()
        self.assertEqual("TTS_SERVICE_PORT=9999\n", env.read_text())

    def test_tts_service_is_linked_enabled_and_restarted_on_new_image(self) -> None:
        """Обновление: запущенный сервис получает новый код — образ собирается заново, сервис перезапускается."""
        for _ in range(2):
            self.install()
            calls = self.calls_log()
            self.calls.unlink()
            self.assertIn(f"systemctl --user link {self.clone}/tts/systemd/tts-service.service", calls)
            self.assertIn("systemctl --user enable tts-service.service", calls)
            self.assertLess(calls.index("docker compose build"),
                            calls.index("systemctl --user restart tts-service.service"))
        self.assertEqual(self.clone / "tts" / "systemd" / "tts-service-service",
                         Path(os.readlink(self.bin / "tts-service-service")))

    def posted(self) -> list[str]:
        """Адреса POST к TTS сервису (curl -X POST <адрес>)."""
        return [call.split()[-1] for call in self.calls_log() if call.startswith("curl ") and "-X POST" in call]

    def test_without_voices_supertonic_3_is_requested_from_catalog(self) -> None:
        self.install()
        self.assertTrue(self.voices.is_dir())
        self.assertEqual(["http://127.0.0.1:8738/voices/sherpa-onnx-supertonic-3-tts-int8-2026-05-11"],
                         self.posted())

    def test_installed_voice_is_not_requested_again(self) -> None:
        voice = self.voices / "supertonic-3"
        voice.mkdir(parents=True)
        (voice / "tts.json").write_text("{}")
        (voice / "voice.bin").write_text("x")
        self.install()
        self.assertEqual([], [call for call in self.calls_log() if call.startswith("curl ")])

    def test_voices_folder_and_service_address_come_from_tts_env(self) -> None:
        """Папка голосов — TTS_VOICES_DIR, адрес — TTS_SERVICE_HOST и TTS_SERVICE_PORT tts/.env; 0.0.0.0 — все адреса
        хоста, запрос идёт на 127.0.0.1."""
        voices = self.root / "my-voices"
        (self.clone / "tts" / ".env").write_text(
            f"TTS_SERVICE_HOST=0.0.0.0\nTTS_SERVICE_PORT=9000\n# папка\nTTS_VOICES_DIR={voices}\n")
        self.install()
        self.assertTrue(voices.is_dir())
        self.assertFalse(self.voices.exists())
        self.assertEqual(["http://127.0.0.1:9000/voices/sherpa-onnx-supertonic-3-tts-int8-2026-05-11"], self.posted())

    def test_unreachable_service_leaves_one_click_step_in_settings(self) -> None:
        done = self.install(STUB_CURL_FAIL="1")
        self.assertIn("Голоса в каталоге", done.stdout)
        self.assertIn("Скачать", done.stdout)

    def test_old_player_hooks_are_removed_and_other_hooks_stay(self) -> None:
        self.write_settings({"hooks": {
            "Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "notify-send done"},
                                                 {"type": "command", "command": "/h/tts-player-hook stop"}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": "/h/tts-player-hook start"}]}],
            "UserPromptSubmit": [{"matcher": "*", "hooks": [
                {"type": "command", "command": "/c/claude-code-hook prompt"}]}]}})
        self.install()
        self.assertEqual({"hooks": {
            "Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "notify-send done"}]}],
            "UserPromptSubmit": [{"matcher": "*", "hooks": [
                {"type": "command", "command": "/c/claude-code-hook prompt"}]}]}},
            self.read_settings())

    def test_claude_tts_is_not_installed(self) -> None:
        self.install()
        claude_tts = ("uv", "claude-tts", "claude-tts-install")
        self.assertEqual([], [call for call in self.calls_log() if call.split()[0] in claude_tts])

    def test_server_and_client_install_both_roles(self) -> None:
        self.install("server", "client")
        calls = self.calls_log()
        self.assertIn("systemctl --user restart tts-server.service", calls)
        self.assertIn("systemctl --user restart tts-service.service", calls)
        self.assertIn(str(self.clone / "bin" / "claude-code-hook"), self.settings.read_text())
        self.assertTrue((self.bin / "tts-player").is_symlink())

    def on_macos(self) -> None:
        self.add_stub("uname", UNAME_STUB)
        self.add_stub("brew", BREW_STUB)

    def test_macos_installs_homebrew_packages(self) -> None:
        self.on_macos()
        self.install()
        [install] = [call for call in self.calls_log() if call.startswith("brew install")]
        self.assertEqual(["pygobject3", "gtk+3", "gstreamer", "adwaita-icon-theme"], install.split()[2:])
        self.assertEqual([], [call for call in self.calls_log() if call.split()[0] in ("apt-get", "dpkg", "sudo")])

    def test_macos_runs_tts_service_under_docker_with_restart_policy_and_no_systemd(self) -> None:
        """systemd на macOS нет: контейнер TTS сервиса держит Docker Desktop (restart: unless-stopped), образ —
        новый."""
        self.on_macos()
        self.install()
        calls = self.calls_log()
        up = "docker compose -f compose.yaml -f compose.macos.yaml up -d"
        self.assertLess(calls.index("docker compose build"), calls.index(up))
        self.assertEqual([], [call for call in calls if call.startswith("systemctl")])
        self.assertEqual(self.clone / "bin" / "tts-player", Path(os.readlink(self.bin / "tts-player")))
        self.assertEqual(["http://127.0.0.1:8738/voices/sherpa-onnx-supertonic-3-tts-int8-2026-05-11"], self.posted())

    def test_macos_restart_policy_is_unless_stopped(self) -> None:
        override = (self.clone / "tts" / "compose.macos.yaml").read_text()
        self.assertIn("restart: unless-stopped", override)

    def test_macos_refuses_server_role_and_writes_nothing(self) -> None:
        self.on_macos()
        done = self.run_script("install.sh", "server", "client")
        self.assertEqual(1, done.returncode)
        self.assertIn("server", done.stderr)
        self.assertIn("Linux", done.stderr)
        self.assertEqual([], self.calls_log())

    def test_macos_refuses_client_without_docker(self) -> None:
        self.on_macos()
        done = self.run_script("install.sh", "client", PATH=self.path_without("docker", "systemctl"))
        self.assertEqual(1, done.returncode)
        self.assertIn("нет docker", done.stderr)
        self.assertEqual([], self.calls_log())

    def test_macos_uninstall_stops_compose_service_without_systemd(self) -> None:
        self.on_macos()
        self.install()
        self.calls.unlink()
        self.uninstall()
        calls = self.calls_log()
        self.assertIn("docker compose -f compose.yaml -f compose.macos.yaml down", calls)
        self.assertEqual([], [call for call in calls if call.startswith("systemctl")])
        self.assertFalse((self.bin / "tts-player").is_symlink())

    def test_refused_without_docker_or_systemctl_and_writes_nothing(self) -> None:
        """Нет docker или systemctl — ошибка до первого шага и для обеих ролей: сервер не ставится наполовину."""
        for roles in (("client",), ("server", "client")):
            for command in ("docker", "systemctl"):
                with self.subTest(roles=roles, command=command):
                    self.calls.unlink(missing_ok=True)
                    done = self.run_script("install.sh", *roles, PATH=self.path_without(command))
                    shutil.rmtree(self.root / "path-without")
                    self.assertEqual(1, done.returncode)
                    self.assertIn(f"нет {command}", done.stderr)
                    self.assertEqual([], self.calls_log())
                    self.assertFalse((self.clone / ".python").exists())
                    self.assertFalse((self.clone / "server" / ".env").exists())

    def uninstall(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        done = self.run_script("uninstall.sh", "client", *args, **env)
        self.assertEqual(0, done.returncode, done.stderr)
        return done

    def test_uninstall_without_role_is_refused_with_roles_hint(self) -> None:
        done = self.run_script("uninstall.sh")
        self.assertEqual(1, done.returncode)
        self.assertIn("server", done.stderr)
        self.assertIn("client", done.stderr)
        self.assertEqual([], self.calls_log())

    def test_uninstall_stops_tts_service_and_removes_links_but_keeps_voices(self) -> None:
        self.install()
        (self.voices / "supertonic-3").mkdir()
        self.calls.unlink()
        self.uninstall()
        self.assertIn("systemctl --user disable --now tts-service.service", self.calls_log())
        self.assertFalse((self.bin / "tts-player").is_symlink())
        self.assertFalse((self.bin / "tts-service-service").is_symlink())
        self.assertFalse((self.clone / ".python").exists())
        self.assertTrue((self.voices / "supertonic-3").is_dir(), "голоса остаются")
        self.assertTrue((self.clone / "tts" / ".env").exists(), "настройки TTS сервиса остаются")

    def test_uninstall_removes_old_player_hooks(self) -> None:
        self.write_settings({"hooks": {"Stop": [{"matcher": "*", "hooks": [
            {"type": "command", "command": "notify-send done"},
            {"type": "command", "command": "/h/tts-player-hook stop"}]}]}})
        self.uninstall()
        self.assertEqual({"hooks": {"Stop": [{"matcher": "*", "hooks": [
            {"type": "command", "command": "notify-send done"}]}]}}, self.read_settings())

    def test_uninstall_without_installed_service_does_not_disable_it(self) -> None:
        self.uninstall(STUB_UNIT_MISSING="1")
        self.assertEqual(["systemctl --user cat tts-service.service"], self.calls_log())

    def test_uninstall_purge_removes_voices_tts_env_and_player_data(self) -> None:
        self.install()
        (self.voices / "supertonic-3").mkdir()
        data = [self.home / ".config" / "tts-player", self.home / ".local" / "state" / "tts-player",
                self.home / ".cache" / "tts-player"]
        for directory in data:
            directory.mkdir(parents=True, exist_ok=True)  # настройки плеера пишет и сама установка (голос)
        self.uninstall("--purge")
        for removed in (self.voices, self.clone / "tts" / ".env", *data):
            self.assertFalse(removed.exists(), removed)

    def test_uninstall_client_leaves_server_role(self) -> None:
        self.install("server", "client")
        self.calls.unlink()
        self.uninstall()
        self.assertNotIn("systemctl --user disable --now tts-server.service", self.calls_log())
        self.assertIn(str(self.clone / "bin" / "claude-code-hook"), self.settings.read_text())
        self.assertTrue((self.bin / "tts-server-service").is_symlink())

    def player_voice(self) -> str | None:
        settings = self.home / ".config" / "tts-player" / "settings.json"
        return json.loads(settings.read_text()).get("voice") if settings.exists() else None

    def test_downloaded_voice_becomes_player_voice(self) -> None:
        self.install()
        self.assertEqual("sherpa-onnx-supertonic-3-tts-int8-2026-05-11", self.player_voice())

    def test_present_voice_becomes_player_voice(self) -> None:
        voice = self.voices / "supertonic-3"
        voice.mkdir(parents=True)
        (voice / "tts.json").write_text("{}")
        (voice / "voice.bin").write_text("x")
        self.install()
        self.assertEqual("supertonic-3", self.player_voice())

    def write_persona(self, persona: dict) -> None:
        config = self.home / ".claude-tts" / "config.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"active_persona": "p", "personas": {"p": persona}}))

    def player_settings(self) -> dict:
        return json.loads((self.home / ".config" / "tts-player" / "settings.json").read_text())

    def test_persona_speed_comes_with_installed_voice(self) -> None:
        """Голос пишет установщик до первого запуска плеера: скорость персоны claude-tts (как у живого config.json —
        Piper, 2.0) идёт вместе с ним, а голос — скачанный, не голос персоны."""
        self.write_persona({"voice": "en_US-hfc_male-medium", "speed": 2.0, "speed_method": "playback"})
        self.install()
        settings = self.player_settings()
        self.assertEqual(("sherpa-onnx-supertonic-3-tts-int8-2026-05-11", 2.0), (settings["voice"], settings["speed"]))

    def test_persona_speaker_and_speed_come_with_installed_voice(self) -> None:
        self.write_persona({"voice_sherpa": "supertonic-3", "speaker_sherpa": 5, "speed": 1.5})
        self.install()
        settings = self.player_settings()
        self.assertEqual(("sherpa-onnx-supertonic-3-tts-int8-2026-05-11", 5, 1.5),
                         (settings["voice"], settings["speaker"], settings["speed"]))

    def test_player_voice_chosen_by_user_stays(self) -> None:
        settings = self.home / ".config" / "tts-player" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"voice": "my-voice"}')
        self.install()
        self.assertEqual("my-voice", self.player_voice())

    def test_running_claude_tts_daemon_is_stopped(self) -> None:
        """Демон прежней установки больше никому не нужен: install.sh client его останавливает, файлы ~/.claude-tts
        не трогает."""
        pid_file = self.home / ".claude-tts" / "daemon.pid"
        pid_file.parent.mkdir()
        pid_file.write_text(str(os.getpid()))
        done = self.install()
        self.assertIn("claude-tts daemon stop", self.calls_log())
        self.assertIn("демон claude-tts", done.stdout)
        self.assertEqual(str(os.getpid()), pid_file.read_text())

    def test_service_script_runs_through_link_without_readlink_f(self) -> None:
        """macOS до 12.3: readlink без -f. tts-service-service через ссылку ~/.local/bin находит каталог tts/ клона."""
        self.add_stub("readlink", '#!/usr/bin/env bash\n'
                                  '[ "$1" = -f ] && { echo "readlink: illegal option -- f" >&2; exit 1; }\n'
                                  'exec /usr/bin/readlink "$@"\n')
        self.add_stub("docker", 'echo "docker $* in $PWD" >> "$STUB_CALLS"\n')
        self.bin.mkdir(parents=True)
        (self.bin / "tts-service-service").symlink_to(self.clone / "tts" / "systemd" / "tts-service-service")
        done = subprocess.run([str(self.bin / "tts-service-service"), "build"], capture_output=True, text=True,
                              env={"PATH": f"{self.stubs}:{os.environ['PATH']}", "STUB_CALLS": str(self.calls)})
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual([f"docker compose build in {self.clone / 'tts'}"], self.calls_log())

