"""Тесты SentenceStore: store/ плеера — чистка остатков, приём присланного предложения."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import tempfile
import unittest
from pathlib import Path

from tts_player.model import Sentence
from tts_player.sentence_store import SentenceStore, parse_sentence

NAME = "tts_queue_S_ab_s3.wav"


class SentenceStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        self.store_dir = self.runtime / "tts-player" / "store"
        self.store = SentenceStore(self.runtime)

    def test_put_writes_file_named_by_receipt(self):
        sentence = self.store.put(b"wav", "0a1f", NAME)
        self.assertEqual(self.store_dir, sentence.path.parent)
        self.assertEqual(f"{sentence.recv_ns}_0a1f_{NAME}", sentence.path.name)
        self.assertEqual(b"wav", sentence.path.read_bytes())
        self.assertEqual(("0a1f", "S", "ab", 3),
                         (sentence.task_id, sentence.session_id, sentence.token, sentence.index))
        self.assertEqual([sentence.path], list(self.store_dir.iterdir()))

    def test_put_keeps_receipt_order(self):
        first = self.store.put(b"1", "unknown", NAME)
        second = self.store.put(b"2", "unknown", NAME)
        self.assertLess(first.recv_ns, second.recv_ns)
        self.assertEqual("unknown", first.task_id)

    def test_put_rejects_bad_task_and_name(self):
        for task_id, name in (("XYZ", NAME), ("", NAME), ("0a", "../x.wav"),
                              ("0a", "tts-1.wav"), ("0a", "tts_queue_S_ab_s1.mp3")):
            with self.subTest(task_id=task_id, name=name):
                with self.assertRaises(ValueError):
                    self.store.put(b"wav", task_id, name)
        self.assertFalse(self.store_dir.exists() and any(self.store_dir.iterdir()))

    def test_put_failure_leaves_nothing(self):
        self.store_dir.mkdir(parents=True)
        self.store_dir.chmod(0o500)
        self.addCleanup(self.store_dir.chmod, 0o700)
        with self.assertRaises(OSError):
            self.store.put(b"wav", "0a", NAME)
        self.store_dir.chmod(0o700)
        self.assertEqual([], list(self.store_dir.iterdir()))

    def test_start_removes_leftovers_but_keeps_saved(self):
        self.store_dir.mkdir(parents=True)
        kept = self.store_dir / "1000000000000000000_aa_tts_queue_S_aa_s0.wav"
        joined = self.store_dir / "tts-1.wav"
        stray = self.store_dir / "1000000000000000001_bb_tts_queue_S_bb_s0.wav"
        for path in (kept, joined, stray):
            path.write_bytes(b"wav")
        with self.assertLogs("tts_player.sentence_store", level="WARNING"):
            self.store.start(keep=frozenset({kept, joined}))
        self.assertEqual(sorted([kept.name, joined.name]),
                         sorted(p.name for p in self.store_dir.iterdir()))

    def test_start_creates_store(self):
        self.store.start()
        self.assertTrue(self.store_dir.is_dir())

    def test_parse_sentence_by_name(self):
        path = self.store_dir / "1760000000123456789_0a1f_tts_queue_S_ab_s3.wav"
        self.assertEqual(Sentence(1760000000123456789, "0a1f", "S", "ab", 3, path),
                         parse_sentence(path))
        old = self.store_dir / "1760000000123456789_tts_queue_S_ab_s3.wav"
        self.assertEqual("unknown", parse_sentence(old).task_id)
        self.assertIsNone(parse_sentence(self.store_dir / "tts-1.wav"))


if __name__ == "__main__":
    unittest.main()
