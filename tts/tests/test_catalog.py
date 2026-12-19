import contextlib
import io
import json
import threading
import unittest
import unittest.mock

from tests.github import make_archive, voice_files
from tests import TIMEOUT
from tests.service import ServiceTestCase
from tests.voices import make_voice
from tts_service.catalog import Catalog
from tts_service.voices import Voices

ARCHIVE = ".tar.bz2"


class CatalogTest(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.github.assets = {
            "supertonic-a" + ARCHIVE: make_archive(voice_files()),
            "supertonic-b" + ARCHIVE: make_archive(voice_files(), top="other"),
            "vits-vctk" + ARCHIVE: b"not a voice",
            "supertonic-notes.txt": b"not an archive",
        }

    def test_catalog_lists_supertonic_archives_with_size_and_installed(self):
        make_voice(self.folder, "supertonic-b")

        status, headers, body = self.request("GET", "/voices/catalog")

        self.assertEqual(200, status)
        self.assertEqual("application/json; charset=utf-8", headers["Content-Type"])
        sizes = {name.removesuffix(ARCHIVE): len(content) for name, content in self.github.assets.items()}
        self.assertEqual([{"id": "supertonic-a", "bytes": sizes["supertonic-a"], "installed": False},
                          {"id": "supertonic-b", "bytes": sizes["supertonic-b"], "installed": True}],
                         json.loads(body))

    def test_catalog_is_502_when_github_answers_an_error(self):
        self.github.release_status = 403

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertError(502, "403", self.request("GET", "/voices/catalog"))

    def test_catalog_is_502_when_github_is_unreachable(self):
        self.github.stop()

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertError(502, "GitHub", self.request("GET", "/voices/catalog"))


class InstallTest(ServiceTestCase):
    def setUp(self):
        super().setUp()
        make_voice(self.folder, "supertonic-old")
        self.github.assets = {"supertonic-a" + ARCHIVE: make_archive(voice_files(speakers=7))}

    def folders(self):
        return sorted(path.name for path in self.folder.iterdir())

    def test_install_downloads_the_voice_and_it_is_in_the_list_of_voices(self):
        status, headers, body = self.request("POST", "/voices/supertonic-a")

        self.assertEqual(201, status, body)
        self.assertEqual("application/json; charset=utf-8", headers["Content-Type"])
        self.assertEqual({"id": "supertonic-a", "speakers": 7}, {k: json.loads(body)[k] for k in ("id", "speakers")})
        voices = json.loads(self.request("GET", "/voices")[2])
        self.assertEqual([("supertonic-a", 7), ("supertonic-old", 10)],
                         [(voice["id"], voice["speakers"]) for voice in voices])
        self.assertEqual(["supertonic-a", "supertonic-old"], self.folders())
        self.assertTrue(json.loads(self.request("GET", "/voices/catalog")[2])[0]["installed"])

    def test_install_of_an_installed_voice_is_200_without_downloading(self):
        self.request("POST", "/voices/supertonic-a")

        status, _, body = self.request("POST", "/voices/supertonic-a")

        self.assertEqual((200, "supertonic-a"), (status, json.loads(body)["id"]))
        self.assertEqual(["supertonic-a" + ARCHIVE], self.github.downloads)

    def test_install_of_a_voice_that_is_not_in_the_catalog_is_404(self):
        for voice_id in ("supertonic-zzz", "vits-vctk", ".."):
            with self.subTest(voice_id=voice_id):
                self.assertError(404, voice_id, self.request("POST", "/voices/" + voice_id))
        self.assertEqual([], self.github.downloads)

    def test_install_of_an_installed_voice_is_200_without_asking_github(self):
        # supertonic-old лежит в папке, но в каталоге его нет
        self.github.release_status = 500

        status, _, body = self.request("POST", "/voices/supertonic-old")

        self.assertEqual((200, "supertonic-old"), (status, json.loads(body)["id"]))
        self.assertEqual([], self.github.downloads)

    def test_install_ignores_assets_with_a_url_that_is_not_http(self):
        self.github.assets["supertonic-file" + ARCHIVE] = make_archive(voice_files())
        self.github.urls["supertonic-file" + ARCHIVE] = "file:///etc/passwd"

        listed = [asset["id"] for asset in json.loads(self.request("GET", "/voices/catalog")[2])]
        self.assertEqual(["supertonic-a"], listed)
        self.assertError(404, "supertonic-file", self.request("POST", "/voices/supertonic-file"))

    def test_install_of_one_voice_does_not_block_another_install_or_a_delete(self):
        self.github.assets["supertonic-b" + ARCHIVE] = make_archive(voice_files(speakers=3))
        gate = self.github.gates["supertonic-a" + ARCHIVE] = threading.Event()
        installing = threading.Thread(target=self.request, args=("POST", "/voices/supertonic-a"))
        installing.start()
        self.addCleanup(installing.join, TIMEOUT)
        self.addCleanup(gate.set)
        self.assertTrue(self.github.started.wait(TIMEOUT))

        self.assertEqual(201, self.request("POST", "/voices/supertonic-b")[0])
        self.assertEqual(204, self.request("DELETE", "/voices/supertonic-old")[0])

    def test_install_is_502_when_the_download_takes_longer_than_the_limit(self):
        with unittest.mock.patch("tts_service.catalog.DOWNLOAD_DEADLINE", 0):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertError(502, "дольше", self.request("POST", "/voices/supertonic-a"))
        self.assertEqual(["supertonic-old"], self.folders())

    def test_install_is_502_when_github_is_down(self):
        self.github.release_status = 500

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertError(502, "500", self.request("POST", "/voices/supertonic-a"))

    def test_voices_do_not_show_the_download_in_progress(self):
        gate = self.github.gates["supertonic-a" + ARCHIVE] = threading.Event()
        installing = threading.Thread(target=self.request, args=("POST", "/voices/supertonic-a"))
        installing.start()
        # очистка идёт с конца: сначала раздача отпускается, потом ждёт POST
        self.addCleanup(installing.join, TIMEOUT)
        self.addCleanup(gate.set)
        self.assertTrue(self.github.started.wait(TIMEOUT))
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            voices = json.loads(self.request("GET", "/voices")[2])

        self.assertEqual((["supertonic-old"], ""), ([voice["id"] for voice in voices], errors.getvalue()))
        self.assertEqual(2, len(self.folders()))

    def test_two_simultaneous_installs_download_once_and_both_succeed(self):
        gate = self.github.gates["supertonic-a" + ARCHIVE] = threading.Event()
        statuses = []
        threads = [threading.Thread(target=lambda: statuses.append(self.request("POST", "/voices/supertonic-a")[0]))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        self.assertTrue(self.github.started.wait(TIMEOUT))
        gate.set()
        for thread in threads:
            thread.join(TIMEOUT)

        self.assertEqual([200, 201], sorted(statuses))
        self.assertEqual(["supertonic-a" + ARCHIVE], self.github.downloads)
        self.assertEqual(["supertonic-a", "supertonic-old"], self.folders())


class BrokenDownloadTest(ServiceTestCase):
    def setUp(self):
        super().setUp()
        make_voice(self.folder, "supertonic-old")

    def assertNotInstalled(self, archive: bytes, word: str):
        self.github.assets = {"supertonic-a" + ARCHIVE: archive}
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertError(502, word, self.request("POST", "/voices/supertonic-a"))
        self.assertEqual(["supertonic-old"], sorted(path.name for path in self.folder.iterdir()))

    def test_cut_download_is_502_and_leaves_the_folder_as_it_was(self):
        archive = make_archive(voice_files())
        self.github.cut = {"supertonic-a" + ARCHIVE: len(archive) // 2}

        self.assertNotInstalled(archive, "скачать")

    def test_download_error_is_502(self):
        self.github.download_status = 404

        self.assertNotInstalled(make_archive(voice_files()), "404")

    def test_broken_archive_is_502(self):
        self.assertNotInstalled(b"not an archive at all", "архив")
        self.assertNotInstalled(make_archive(voice_files())[:-20], "архив")

    def test_archive_without_tts_json_or_voice_bin_is_502(self):
        for name in voice_files():
            with self.subTest(missing=name):
                files = {other: content for other, content in voice_files().items() if other != name}
                self.assertNotInstalled(make_archive(files), name)

    def test_archive_with_a_path_outside_the_folder_is_502(self):
        self.assertNotInstalled(make_archive({**voice_files(), "../../evil": b"x"}), "evil")

    def test_archive_that_is_not_one_voice_folder_is_502(self):
        self.assertNotInstalled(make_archive(voice_files(), top=""), "архив")
        self.assertNotInstalled(make_archive({**voice_files(), "../second/tts.json": b"{}"}), "архив")


class RemoveTest(ServiceTestCase):
    def setUp(self):
        super().setUp()
        make_voice(self.folder, "supertonic-a")
        make_voice(self.folder, "supertonic-b")

    def synthesize(self, voice):
        body = {"text": "Привет.", "voice": voice, "speaker": 0, "speed": 1.0, "lang": "ru"}
        return self.request("POST", "/synthesize", body)[0]

    def test_delete_removes_the_voice_folder(self):
        status, _, body = self.request("DELETE", "/voices/supertonic-a")

        self.assertEqual((204, b""), (status, body))
        self.assertEqual(["supertonic-b"], [voice["id"] for voice in json.loads(self.request("GET", "/voices")[2])])
        self.assertEqual(["supertonic-b"], sorted(path.name for path in self.folder.iterdir()))

    def test_delete_of_a_missing_voice_or_a_folder_that_is_not_a_voice_is_404_and_changes_nothing(self):
        (self.folder / "no-json").mkdir()
        (self.folder / ".tmp-x").mkdir()
        for voice_id in ("supertonic-zzz", "..", ".tmp-x", "no-json"):
            with self.subTest(voice_id=voice_id):
                self.assertError(404, voice_id, self.request("DELETE", "/voices/" + voice_id))
        self.assertEqual([".tmp-x", "no-json", "supertonic-a", "supertonic-b"],
                         sorted(path.name for path in self.folder.iterdir()))

    def test_delete_unloads_the_model(self):
        self.assertEqual(200, self.synthesize("supertonic-a"))
        self.assertEqual(200, self.synthesize("supertonic-b"))
        self.request("DELETE", "/voices/supertonic-a")
        make_voice(self.folder, "supertonic-a")

        self.assertEqual(200, self.synthesize("supertonic-a"))
        self.assertEqual(200, self.synthesize("supertonic-b"))

        self.assertEqual(["supertonic-a", "supertonic-b", "supertonic-a"], [path.name for path in self.engine.loads])


class LeftoversTest(ServiceTestCase):
    def test_clear_temp_removes_only_temporary_folders(self):
        make_voice(self.folder, "supertonic-a")
        (self.folder / ".tmp-abc").mkdir()
        (self.folder / ".tmp-abc" / "archive").write_bytes(b"half")
        (self.folder / ".other").mkdir()

        Catalog(self.github.url, Voices(self.folder)).clear_temp()

        self.assertEqual([".other", "supertonic-a"], sorted(path.name for path in self.folder.iterdir()))


if __name__ == "__main__":
    unittest.main()
