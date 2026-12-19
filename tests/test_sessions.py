"""Тесты Sessions: реестр сессий серверов, о которых знает плеер, и файл sessions.json."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import os
import tempfile
import unittest
from pathlib import Path

from tts_player.sessions import Session, SessionKey, Sessions, read_sessions, sessions_path

SERVER = "http://127.0.0.1:8737"
OTHER = "http://10.0.0.2:8737"
U1 = SessionKey(SERVER, "u1")
U2 = SessionKey(SERVER, "u2")
U3 = SessionKey(SERVER, "u3")


def entry(key: SessionKey, project: str) -> dict:
    return {"server": key.server, "id": key.id, "project": project}


def active(key: SessionKey) -> dict:
    return {"server": key.server, "id": key.id}


class SessionsCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = sessions_path(self.root)
        self.sessions = Sessions(self.path)

    def file_data(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def write_raw(self, text):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")


class PathTest(unittest.TestCase):
    def test_sessions_path(self):
        self.assertEqual(sessions_path(Path("/run/user/1")), Path("/run/user/1/tts-player/sessions.json"))


class AddTest(SessionsCase):
    def test_first_add_writes_file_with_server_and_folder_name(self):
        self.assertTrue(self.sessions.add(U1, "/home/u/Programs/TTSReader/"))
        self.assertEqual(self.file_data(), {"active": None, "sessions": [entry(U1, "TTSReader")]})

    def test_session_without_cwd_has_empty_project(self):
        self.assertTrue(self.sessions.add(U1, None))
        self.assertEqual([Session(SERVER, "u1", "")], self.sessions.sessions)

    def test_same_id_on_two_servers_is_two_sessions(self):
        self.assertTrue(self.sessions.add(U1, "/a/one"))
        self.assertTrue(self.sessions.add(SessionKey(OTHER, "u1"), "/b/one"))
        self.assertEqual([U1, SessionKey(OTHER, "u1")], [s.key for s in self.sessions.sessions])

    def test_second_add_appends_and_keeps_active(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.select(U1)
        self.sessions.add(U2, "/a/two")
        self.assertEqual(self.sessions.sessions, [Session(SERVER, "u1", "one"), Session(SERVER, "u2", "two")])
        self.assertEqual(self.sessions.active, U1)
        self.assertEqual(self.file_data()["active"], active(U1))

    def test_repeated_add_returns_false_and_does_not_rewrite(self):
        self.sessions.add(U1, "/a/one")
        os.utime(self.path, (1, 1))
        before = self.path.read_text(encoding="utf-8")
        self.assertFalse(self.sessions.add(U1, "/a/other"))
        self.assertEqual(self.path.stat().st_mtime, 1)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_has(self):
        self.sessions.add(U1, "/a/one")
        self.assertTrue(self.sessions.has(U1))
        self.assertFalse(self.sessions.has(U2))
        self.assertFalse(self.sessions.has(SessionKey(OTHER, "u1")))

    def test_sessions_property_is_copy(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.sessions.clear()
        self.assertEqual(len(self.sessions.sessions), 1)


class NameTest(SessionsCase):
    def test_unnamed_session_takes_folder_of_cwd(self):
        self.sessions.add(U1, None)
        self.assertTrue(self.sessions.name(U1, "/a/named/"))
        self.assertEqual([Session(SERVER, "u1", "named")], self.sessions.sessions)
        self.assertEqual([entry(U1, "named")], self.file_data()["sessions"])

    def test_named_unknown_or_without_cwd_is_not_renamed(self):
        self.sessions.add(U1, "/a/one")
        os.utime(self.path, (1, 1))
        self.assertFalse(self.sessions.name(U1, "/a/other"))
        self.assertFalse(self.sessions.name(U2, "/a/other"))
        self.sessions.add(U2, None)
        os.utime(self.path, (1, 1))
        self.assertFalse(self.sessions.name(U2, None))
        self.assertEqual(1, self.path.stat().st_mtime)
        self.assertEqual("one", self.sessions.sessions[0].project)


class RemoveTest(SessionsCase):
    def test_remove_active_resets_active(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.select(U1)
        self.assertTrue(self.sessions.remove(U1))
        self.assertEqual(self.sessions.sessions, [])
        self.assertIsNone(self.sessions.active)
        self.assertEqual(self.file_data(), {"active": None, "sessions": []})

    def test_remove_inactive_keeps_active(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.select(U1)
        self.sessions.add(U2, "/a/two")
        self.assertTrue(self.sessions.remove(U2))
        self.assertEqual(self.sessions.sessions, [Session(SERVER, "u1", "one")])
        self.assertEqual(self.sessions.active, U1)
        self.assertEqual(self.file_data()["active"], active(U1))

    def test_remove_missing_returns_false(self):
        self.assertFalse(self.sessions.remove(SessionKey(SERVER, "nope")))


class SelectTest(SessionsCase):
    def test_select_listed_makes_it_active_in_file(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.add(U2, "/a/two")
        self.assertTrue(self.sessions.select(U2))
        self.assertEqual(self.sessions.active, U2)
        self.assertEqual(self.file_data(), {"active": active(U2), "sessions": [
            entry(U1, "one"), entry(U2, "two")]})

    def test_select_after_active_removed(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.add(U2, "/a/two")
        self.sessions.remove(U1)
        self.assertTrue(self.sessions.select(U2))
        self.assertEqual(self.file_data()["active"], active(U2))

    def test_select_active_or_unknown_returns_false_and_does_not_rewrite(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.select(U1)
        os.utime(self.path, (1, 1))
        self.assertFalse(self.sessions.select(U1))
        self.assertFalse(self.sessions.select(SessionKey(OTHER, "u1")))
        self.assertEqual(self.sessions.active, U1)
        self.assertEqual(self.path.stat().st_mtime, 1)

    def test_move_puts_session_at_index_and_keeps_active(self):
        for key in (U1, U2, U3):
            self.sessions.add(key, f"/a/{key.id}")
        self.sessions.select(U2)
        self.assertTrue(self.sessions.move(U3, 0))
        self.assertEqual([U3, U1, U2], [s.key for s in self.sessions.sessions])
        self.assertTrue(self.sessions.move(U3, 2))
        self.assertEqual([U1, U2, U3], [s.key for s in read_sessions(self.path)[1]])
        self.assertEqual(active(U2), self.file_data()["active"])

    def test_move_clamps_index_to_list_edges(self):
        for key in (U1, U2):
            self.sessions.add(key, f"/a/{key.id}")
        self.assertTrue(self.sessions.move(U1, 99))
        self.assertEqual([U2, U1], [s.key for s in self.sessions.sessions])
        self.assertTrue(self.sessions.move(U1, -5))
        self.assertEqual([U1, U2], [s.key for s in self.sessions.sessions])

    def test_move_same_place_or_unknown_returns_false_and_does_not_rewrite(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.add(U2, "/a/two")
        os.utime(self.path, (1, 1))
        self.assertFalse(self.sessions.move(U1, 0))
        self.assertFalse(self.sessions.move(SessionKey(SERVER, "nope"), 1))
        self.assertEqual(self.path.stat().st_mtime, 1)

    def test_deselect_leaves_no_active_in_file(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.select(U1)
        self.assertTrue(self.sessions.deselect())
        self.assertIsNone(self.sessions.active)
        self.assertEqual(self.file_data(), {"active": None, "sessions": [entry(U1, "one")]})

    def test_deselect_without_active_returns_false_and_does_not_rewrite(self):
        self.sessions.add(U1, "/a/one")
        os.utime(self.path, (1, 1))
        self.assertFalse(self.sessions.deselect())
        self.assertEqual(self.path.stat().st_mtime, 1)


class LoadTest(SessionsCase):
    def test_load_after_other_instance_wrote(self):
        self.sessions.add(U1, "/a/one")
        self.sessions.add(U2, "/a/two")
        self.sessions.select(U1)
        other = Sessions(self.path)
        other.load()
        self.assertEqual(other.sessions, [Session(SERVER, "u1", "one"), Session(SERVER, "u2", "two")])
        self.assertEqual(other.active, U1)

    def test_load_without_file(self):
        self.sessions.load()
        self.assertEqual(self.sessions.sessions, [])
        self.assertIsNone(self.sessions.active)

    def test_load_broken_files_warn_and_empty(self):
        broken = [
            "не json",
            json.dumps({"active": None, "sessions": "x"}),
            json.dumps({"active": {"server": SERVER, "id": "zz"}, "sessions": [entry(U1, "p")]}),
            # файл до серверов: сессии без адреса сервера не переносятся
            json.dumps({"active": "u1", "sessions": [{"id": "u1", "project": "p"}]}),
        ]
        for text in broken:
            with self.subTest(text=text):
                self.write_raw(text)
                with self.assertLogs("tts_player.sessions", "WARNING"):
                    self.sessions.load()
                self.assertEqual(self.sessions.sessions, [])
                self.assertIsNone(self.sessions.active)


class WriteFailureTest(SessionsCase):
    def test_readonly_dir_warns_and_keeps_memory(self):
        self.path.parent.mkdir(parents=True)
        self.path.parent.chmod(0o500)
        self.addCleanup(self.path.parent.chmod, 0o700)
        with self.assertLogs("tts_player.sessions", "WARNING"):
            self.assertTrue(self.sessions.add(U1, "/a/one"))
        self.assertEqual(self.sessions.sessions, [Session(SERVER, "u1", "one")])


class ReadSessionsTest(SessionsCase):
    def test_missing_file(self):
        self.assertEqual(read_sessions(self.path), (None, []))

    def test_valid_file(self):
        self.write_raw(json.dumps({"active": active(U1), "sessions": [entry(U1, "p")]}))
        self.assertEqual(read_sessions(self.path), (U1, [Session(SERVER, "u1", "p")]))

    def test_broken_file_raises_value_error(self):
        self.write_raw("{")
        with self.assertRaises(ValueError):
            read_sessions(self.path)

    def test_wrong_shape_raises_value_error(self):
        for data in ([], {"active": None}, {"active": None, "sessions": [1]},
                     {"active": 5, "sessions": []}, {"active": None, "sessions": [{"id": "u1", "project": "p"}]},
                     {"active": {"server": SERVER}, "sessions": [entry(U1, "p")]}):
            with self.subTest(data=data):
                self.write_raw(json.dumps(data))
                with self.assertRaises(ValueError):
                    read_sessions(self.path)


if __name__ == "__main__":
    unittest.main()
