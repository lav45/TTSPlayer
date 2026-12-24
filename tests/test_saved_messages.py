"""Тесты SavedMessages: снимок очереди в messages.json при выходе и обратно при старте."""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import json
import tempfile
import unittest
from pathlib import Path

from tts_player.model import Message, Sentence, SpeechVoice
from tts_player.queue import QueueSnapshot
from tts_player.saved_messages import SavedMessages
from tts_player.sessions import SessionKey

S0 = "1000000000000000001_aa_tts_queue_S_aa_s0.wav"
S1 = "1000000000000000002_aa_tts_queue_S_aa_s1.wav"
VOICE = SpeechVoice("supertonic-3", 3, "ru", 1.5)
SERVER = "http://127.0.0.1:8737"
OTHER = "http://10.0.0.2:8737"
HEARD = {SERVER: {3: 100.5, 9: 200.0}, OTHER: {1: 50.0}}  # номер → когда прослушано
NAMES = {SessionKey(SERVER, "gone"): ("proj", 300.0)}  # убранные здесь сессии: папка и когда убрана


class SavedMessagesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = root / "store"
        self.store.mkdir()
        self.path = root / "messages.json"
        self.saved = SavedMessages(self.path, self.store)

    def sentence(self, name: str, index: int) -> Sentence:
        path = self.store / name
        path.write_bytes(b"wav")
        return Sentence(int(name[:19]), "aa", "S", "aa", index, path)

    def snapshot(self) -> QueueSnapshot:
        unheard = Message(SERVER, "S", 10, project="/w/p", text="Привет", voice=VOICE, title="Привет",
                          task_ids={"aa", "bb"},
                          sentences=[self.sentence(S0, 0), self.sentence(S1, 1)],
                          received_at=5.0)
        heard = Message(OTHER, "N", 11, text="пока", voice=SpeechVoice("other", 0, "en", 1.0),
                        task_ids={"cc"}, received_at=6.0, heard=True, played_indices={0, 2})
        not_sent = Message(SERVER, "S", 12, sent=False, no_text=True)
        deferred = Message(SERVER, "B", 13, text="Раз. Два.", voice=VOICE, received_at=8.0,
                           task_ids={"dd"}, deferred=True, pieces={"dd": 0})
        return QueueSnapshot([unheard, heard, not_sent, deferred], [unheard],
                             {"aa": 1, "bb": 3, "cc": 2, "dd": 4}, 3)

    def fields(self, message: Message) -> tuple:
        return (message.server, message.session_id, message.number, message.no_text, message.project, message.text, message.voice,
                message.task_ids, message.sentences, message.received_at,
                message.sent, message.heard, message.deferred,
                message.played_indices, message.pieces, message.title)

    def test_round_trip_and_file_kept_after_load(self):
        """Файл остаётся после чтения: процесс, убитый до следующей записи, найдёт его снова."""
        snapshot = self.snapshot()
        self.saved.save(snapshot, HEARD, NAMES)
        loaded, heard, names = self.saved.load()
        self.assertEqual(len(snapshot.messages), len(self.saved.load()[0].messages))
        self.assertEqual((HEARD, NAMES), (heard, names))
        self.assertEqual([self.fields(m) for m in snapshot.messages],
                         [self.fields(m) for m in loaded.messages])
        self.assertEqual([loaded.messages[0]], loaded.started)
        self.assertEqual(({"aa": 1, "bb": 3, "cc": 2, "dd": 4}, 3),
                         (loaded.task_order, loaded.delivered))

    def test_saved_file_names_are_relative_to_store(self):
        self.saved.save(self.snapshot(), HEARD, NAMES)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual([S0, S1], data["messages"][0]["sentences"])

    def test_missing_files_are_dropped(self):
        """Пропавшее предложение выпадает; без всех — «без звука» и при play
        переозвучивается."""
        self.saved.save(self.snapshot(), HEARD, NAMES)
        (self.store / S1).unlink()
        message = self.saved.load()[0].messages[0]
        self.assertEqual([S0], [s.path.name for s in message.sentences])

    def test_no_file_gives_empty_snapshot_silently(self):
        with self.assertNoLogs("tts_player.saved_messages", "WARNING"):
            loaded = self.saved.load()
        self.assertEqual((QueueSnapshot([], [], {}, 0), {}, {}), loaded)

    def test_file_before_servers_is_not_carried_over(self):
        """messages.json сообщений демона (version 1, без сервера и номера): сообщения не переносятся,
        сообщения придут с серверов; файл заменит следующая запись."""
        self.path.write_text(json.dumps({"version": 1, "task_order": {}, "delivered": 0, "messages": [
            {"session_id": "S", "text": "старое"}]}), encoding="utf-8")
        with self.assertLogs("tts_player.saved_messages", "INFO"):
            loaded = self.saved.load()
        self.assertEqual((QueueSnapshot([], [], {}, 0), {}, {}), loaded)

    def test_corrupt_file_warns_and_starts_empty(self):
        item = {"server": SERVER, "session_id": "S", "number": 1, "no_text": False, "project": None,
                "text": None, "voice": None, "task_ids": [], "received_at": None, "sent": True,
                "heard": False, "deferred": False, "started": False, "sentences": [],
                "played_indices": [], "pieces": {}}
        good = json.dumps({"version": 2, "heard": {}, "names": [], "task_order": {}, "delivered": 0, "messages": [item]})
        self.path.write_text(good, encoding="utf-8")
        self.assertEqual(1, len(self.saved.load()[0].messages))  # испорчено ниже ровно одно поле
        bad_index = json.dumps({"version": 2, "heard": {}, "names": [], "task_order": {}, "delivered": 0, "messages": [
            {**item, "played_indices": [-1]}]})
        bad_voice = json.dumps({"version": 2, "heard": {}, "names": [], "task_order": {}, "delivered": 0, "messages": [
            {**item, "voice": {"voice": "v", "speaker": -1, "lang": "ru", "speed": 1.0}}]})
        bad_number = json.dumps({"version": 2, "heard": {}, "names": [], "task_order": {}, "delivered": 0, "messages": [
            {**item, "number": "1"}]})
        bad_names = json.dumps({"version": 2, "heard": {}, "names": [[SERVER, "s", 5, 1.0]], "task_order": {},
                                "delivered": 0, "messages": []})
        bad_heard = json.dumps({"version": 2, "names": [], "heard": {SERVER: [[-1, 1.0]]}, "task_order": {}, "delivered": 0,
                                "messages": []})
        bad_heard_time = json.dumps({"version": 2, "names": [], "heard": {SERVER: [[1, "вчера"]]}, "task_order": {},
                                     "delivered": 0, "messages": []})
        for text in ("{не json", "[]", '{"version": 2, "messages": [{"text": 1}]}', bad_index, bad_voice,
                     bad_number, bad_heard, bad_heard_time, bad_names):
            self.path.write_text(text, encoding="utf-8")
            with self.assertLogs("tts_player.saved_messages", "WARNING"):
                loaded, heard, names = self.saved.load()
            self.assertEqual([], loaded.messages)

    def test_save_failure_warns(self):
        saved = SavedMessages(self.store / "missing" / "messages.json", self.store)
        with self.assertLogs("tts_player.saved_messages", "WARNING"):
            saved.save(self.snapshot(), HEARD, NAMES)


if __name__ == "__main__":
    unittest.main()
