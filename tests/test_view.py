import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import time
import unittest
from pathlib import Path

from tts_player.model import Message, Sentence
from tts_player.player import PlayerState
from tts_player.sessions import Session, SessionKey
from tts_player.text_speaker import TextState
from tts_player.tts_client import CatalogVoice
from dataclasses import replace

from tts_player.view import (CatalogRow, MessageRow, ServerListed, SessionRow, TrackBar, TrackWindow, track_bar,
                             catalog_rows,
                             dragged_rows, drop_gap,
                             format_size, gap_row, play_pause_enabled,
                             play_pause_label, position_label, rows, session_rows,
                             stop_enabled, text_play_enabled,
                             text_play_pause_label, text_position_label, tree_rows, with_server)

CREATED_AT = 1_700_000_000.0


def hms(seconds: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(seconds))


SERVER = "http://127.0.0.1:8737"


def message(task="t", sentences=None, **kw) -> Message:
    return Message(SERVER, "s", 1, task_ids={task}, sentences=sentences or [], **kw)


def state(status="idle", current=None, position_s=0.0, length_s=0.0, messages=(),
          lengths=None, sessions=(), active=None) -> PlayerState:
    messages = list(messages)
    lengths = [0.0] * len(messages) if lengths is None else lengths
    return PlayerState(status, current, position_s, length_s, messages, False, lengths,
                       list(sessions), active)


def sentence(recv_s: float) -> Sentence:
    return Sentence(int(recv_s * 1e9), "unknown", "s", "t", 0, Path("/nonexistent.wav"))


class RowsTest(unittest.TestCase):
    def test_order_index_current_and_heard(self):
        a = message("a", heard=True)
        b = message("b")
        result = rows(state("playing", b, messages=[a, b]))
        self.assertEqual([r.index for r in result], [0, 1])
        self.assertEqual([r.current for r in result], [False, True])
        self.assertEqual([r.heard for r in result], [True, False])

    def test_time_is_own_column(self):
        m = message(received_at=CREATED_AT, project="p", text="Готово")
        row = rows(state(messages=[m]))[0]
        self.assertEqual(("Готово", hms(CREATED_AT)), (row.title, row.time))

    def test_title_without_text_is_project(self):
        for text in (None, "", "  \n"):
            m = message(received_at=CREATED_AT, project="/home/u/proj/", text=text)
            self.assertEqual("proj", rows(state(messages=[m]))[0].title)

    def test_title_without_text_and_project(self):
        for project in (None, "", "/"):
            m = message(sentences=[sentence(CREATED_AT)], project=project)
            self.assertEqual("—", rows(state(messages=[m]))[0].title)

    def test_title_without_text_from_server_says_so(self):
        """Сервер текста не отдал (нет сообщения или связи): строка так и называется."""
        m = message(received_at=CREATED_AT, project="p", no_text=True)
        self.assertEqual("нет текста", rows(state(messages=[m]))[0].title)

    def test_title_from_server_before_and_after_text(self):
        """Заголовок сервера показывается сразу, без текста, и не меняется, когда текст скачан."""
        m = message(received_at=CREATED_AT, project="p", title="Причина в принудительном gc…")
        self.assertEqual("Причина в принудительном gc…", rows(state(messages=[m]))[0].title)
        m.text = "Причина в принудительном gc после каждого запроса"
        self.assertEqual("Причина в принудительном gc…", rows(state(messages=[m]))[0].title)
        m.no_text = True
        self.assertEqual("нет текста", rows(state(messages=[m]))[0].title)

    def test_title_is_first_words_of_text(self):
        m = message(received_at=CREATED_AT, project="p", text="Готово:  тесты\nпрошли.")
        self.assertEqual("Готово: тесты прошли.", rows(state(messages=[m]))[0].title)

    def test_title_text_cut_to_first_words(self):
        text = "один два три четыре пять шесть семь восемь девять десять"
        m = message(received_at=CREATED_AT, project="p", text=text)
        self.assertEqual("один два три четыре пять шесть семь восемь…",
                         rows(state(messages=[m]))[0].title)

    def test_time_without_hook_task_arrival_is_first_sentence(self):
        m = message(sentences=[sentence(CREATED_AT), sentence(CREATED_AT + 500)], project="p")
        self.assertEqual(hms(CREATED_AT), rows(state(messages=[m]))[0].time)

    def test_time_is_hook_task_arrival_before_and_after_sentences(self):
        """Сообщение есть в списке с прихода задачи хука; время не прыгает ни с первым
        предложением, ни с переозвучкой."""
        m = message(received_at=CREATED_AT, project="p")
        self.assertEqual(hms(CREATED_AT), rows(state(messages=[m]))[0].time)
        m.sentences.append(sentence(CREATED_AT + 700))
        self.assertEqual(hms(CREATED_AT), rows(state(messages=[m]))[0].time)

    def test_time_unknown(self):
        self.assertEqual("--:--:--", rows(state(messages=[message()]))[0].time)

    def test_duration_has_no_pending_mark(self):
        growing, deferred = message("a"), message("b", deferred=True)
        result = rows(state(messages=[growing, deferred], lengths=[4.0, 0.0]))
        self.assertEqual([r.duration for r in result], ["0:04", "0:00"])

    def test_duration_hours(self):
        m = message()
        self.assertEqual(rows(state(messages=[m], lengths=[3725.0]))[0].duration, "1:02:05")


class SessionRowsTest(unittest.TestCase):
    SESSIONS = [Session(SERVER, "1dd2b064-b8fd-4c1e-9a77-000000000001", "TTSReader"),
                Session(SERVER, "abcdef12-0000-4000-8000-000000000002", "")]

    def test_titles_keys_and_open(self):
        result = session_rows(state(sessions=self.SESSIONS, active=self.SESSIONS[0].key))
        self.assertEqual(result, [
            SessionRow("TTSReader · 1dd2b064", True, self.SESSIONS[0].key),
            SessionRow("— · abcdef12", False, self.SESSIONS[1].key)])

    def test_same_id_on_other_server_is_not_open(self):
        other = Session("http://10.0.0.2:8737", self.SESSIONS[0].id, "TTSReader")
        result = session_rows(state(sessions=[*self.SESSIONS, other], active=self.SESSIONS[0].key))
        self.assertEqual([True, False, False], [r.open for r in result])

    def test_none_open(self):
        current = state(sessions=self.SESSIONS)
        self.assertEqual([r.open for r in session_rows(current)], [False, False])

    def test_empty(self):
        self.assertEqual(session_rows(state()), [])


class TreeRowsTest(unittest.TestCase):
    SESSIONS = SessionRowsTest.SESSIONS

    def test_messages_follow_open_session_header(self):
        a, b = message("a", received_at=CREATED_AT), message("b", received_at=CREATED_AT)
        current = state("playing", b, messages=[a, b], lengths=[1.0, 2.0],
                        sessions=self.SESSIONS, active=self.SESSIONS[1].key)
        result = tree_rows(current)
        self.assertEqual([type(r) for r in result], [SessionRow, SessionRow, MessageRow, MessageRow])
        self.assertEqual(result[1:], [session_rows(current)[1], *rows(current)])

    def test_all_closed_shows_only_headers(self):
        current = state(sessions=self.SESSIONS)
        self.assertEqual(tree_rows(current), session_rows(current))

    def test_empty(self):
        self.assertEqual(tree_rows(state()), [])


class TrackWindowTest(unittest.TestCase):
    """Окно дорожек открытой папки: 8 сообщений, хвост 3."""
    SESSIONS = SessionRowsTest.SESSIONS

    def setUp(self):
        self.messages = [message(str(i)) for i in range(8)]
        self.track = TrackWindow()
        self.state = state(messages=self.messages, sessions=self.SESSIONS, active=self.SESSIONS[0].key)
        self.state = replace(self.state, tail=3, older=False)

    def frame(self, **changes) -> list[int]:
        self.state = replace(self.state, **changes)
        return list(self.track.frame(self.state))

    def test_default_is_last_tail_messages_down_disabled_up_enabled(self):
        self.assertEqual([5, 6, 7], self.frame())
        self.assertEqual((True, False), (self.track.can_up(self.state), self.track.can_down()))

    def test_up_moves_one_older_and_down_returns(self):
        self.frame()
        self.assertFalse(self.track.up())
        self.assertEqual([4, 5, 6], self.frame())
        self.assertTrue(self.track.can_down())
        self.track.down()
        self.assertEqual([5, 6, 7], self.frame())
        self.assertFalse(self.track.can_down())

    def test_at_top_up_asks_older_only_while_server_has_more(self):
        for _ in range(5):
            self.frame()
            self.track.up()
        self.assertEqual([0, 1, 2], self.frame())
        self.assertFalse(self.track.can_up(self.state))
        self.assertTrue(self.track.can_up(replace(self.state, older=True)))
        self.assertTrue(self.track.up())

    def test_page_arriving_after_up_at_top_moves_one_older(self):
        short = self.messages[5:]
        self.assertEqual([0, 1, 2], self.frame(messages=short))
        self.assertTrue(self.track.up())
        self.assertEqual([4, 5, 6], self.frame(messages=self.messages))

    def test_down_before_page_arrives_cancels_waiting(self):
        for _ in range(6):
            self.frame()
            self.track.up()
        self.assertEqual([0, 1, 2], self.frame())
        self.track.down()
        self.assertEqual([1, 2, 3], self.frame())
        self.assertEqual([1, 2, 3], self.frame())

    def test_shifted_window_stays_on_new_messages(self):
        self.frame()
        self.track.up()
        self.frame()
        self.assertEqual([4, 5, 6], self.frame(messages=[*self.messages, message("new")]))

    def test_current_leaving_window_brings_it_back(self):
        self.assertEqual([2, 3, 4], self.frame(current=self.messages[2]))
        self.assertEqual([3, 4, 5], self.frame(current=self.messages[5]))
        self.assertEqual([5, 6, 7], self.frame(current=self.messages[7]))

    def test_same_current_does_not_pull_window(self):
        self.frame(current=self.messages[7])
        self.track.up()
        self.assertEqual([4, 5, 6], self.frame())

    def test_other_folder_resets_to_last(self):
        self.frame()
        self.track.up()
        self.frame()
        self.frame(active=self.SESSIONS[1].key)
        self.assertEqual([5, 6, 7], self.frame(active=self.SESSIONS[0].key))

    def test_tree_rows_shows_window_of_open_folder(self):
        tree = tree_rows(self.state, self.track)
        self.assertEqual([5, 6, 7], [r.index for r in tree if isinstance(r, MessageRow)])

    def test_track_bar_dots_per_message_window_shown_current_marked(self):
        bar = track_bar(replace(self.state, current=self.messages[6]), self.track)
        self.assertEqual(TrackBar(True, False, ("hidden",) * 5 + ("shown", "current", "shown")), bar)

    def test_queue_trimmed_to_tail_with_older_pages_on_server_has_up(self):
        """Очередь держит не больше хвоста: ▲ доступна по страницам назад на сервере, а не по длине очереди."""
        bar = track_bar(replace(self.state, messages=self.messages[:3], older=True), self.track)
        self.assertEqual(TrackBar(True, False, ("shown",) * 3), bar)

    def test_arrows_disabled_when_whole_session_fits_window(self):
        bar = track_bar(replace(self.state, messages=self.messages[:3], older=False), self.track)
        self.assertEqual(TrackBar(False, False, ("shown",) * 3), bar)

    def test_many_messages_give_ten_dots_by_share_of_queue(self):
        many = [message(str(i)) for i in range(10000)]
        bar = track_bar(replace(self.state, messages=many, current=many[5000]), self.track)
        self.assertEqual(("hidden",) * 5 + ("current",) + ("hidden",) * 4, bar.dots)  # окно — у текущего
        bar = track_bar(replace(self.state, messages=many, current=None), TrackWindow())
        self.assertEqual(("hidden",) * 9 + ("shown",), bar.dots)  # окно последних — нижняя точка

    def test_track_bar_without_open_folder_is_empty(self):
        self.assertEqual(TrackBar(), track_bar(replace(self.state, active=None), self.track))


class DropTest(unittest.TestCase):
    """Перетаскивание папки: дерево [0] A, [1] B открыта, [2-3] её дорожки, [4] C, [5] D."""

    def setUp(self):
        sessions = [Session(SERVER, i, "p") for i in ("A", "B", "C", "D")]
        self.items = tree_rows(state(messages=[message("x"), message("y")], sessions=sessions,
                                     active=SessionKey(SERVER, "B")))

    def test_gap_over_folder_is_above_or_below_it_by_half(self):
        self.assertEqual([0, 1, 2, 3, 3, 4],
                         [drop_gap(self.items, i, lower) for i, lower in
                          ((0, False), (0, True), (1, True), (4, True), (5, False), (5, True))])

    def test_gap_over_track_is_after_open_folder_below_rows_is_end(self):
        self.assertEqual([2, 2, 4, 4], [drop_gap(self.items, 2, False), drop_gap(self.items, 3, True),
                                        drop_gap(self.items, None, False), drop_gap(self.items, 9, False)])

    def test_dragged_rows_are_folder_and_tracks_of_open(self):
        self.assertEqual([[0], [1, 2, 3], [5]],
                         [dragged_rows(self.items, SessionKey(SERVER, i)) for i in ("A", "B", "D")])

    def test_gap_is_drawn_above_its_folder_or_below_last_row(self):
        self.assertEqual([(0, True), (1, True), (4, True), (5, False)],
                         [gap_row(self.items, g) for g in (0, 1, 2, 4)])


class LabelsTest(unittest.TestCase):
    def test_position(self):
        m = message()
        self.assertEqual(position_label(state("playing", m, 5.4, 125.0)), "0:05 / 2:05")

    def test_position_without_current(self):
        self.assertEqual(position_label(state()), "0:00 / 0:00")

    def test_play_pause_per_status(self):
        m = message()
        expected = {"playing": "⏸", "paused": "⏵", "stopped": "⏵", "idle": "⏵"}
        for status, label in expected.items():
            self.assertEqual(play_pause_label(state(status, m)), label, status)


class ControlsTest(unittest.TestCase):
    def test_play_pause_enabled_with_current(self):
        m = message(heard=True)
        for status in ("playing", "paused", "stopped", "idle"):
            self.assertTrue(play_pause_enabled(state(status, m, messages=[m])), status)

    def test_play_pause_enabled_idle_without_messages(self):
        self.assertFalse(play_pause_enabled(state("idle")))

    def test_play_pause_enabled_idle_with_any_message(self):
        """Без текущего play/pause играет последнее — прослушанное тоже."""
        heard, unheard = message("a", heard=True), message("b")
        self.assertTrue(play_pause_enabled(state("idle", messages=[heard, unheard])))
        self.assertTrue(play_pause_enabled(state("idle", messages=[heard])))

    def test_stop_enabled_only_with_current(self):
        """⏹ снимает курсор: есть текущее — в любом статусе, доигранное в idle тоже."""
        m = message(heard=True)
        for status in ("playing", "paused", "stopped", "idle"):
            self.assertTrue(stop_enabled(state(status, m, messages=[m])), status)
        self.assertFalse(stop_enabled(state("idle", messages=[m])))


class CatalogViewTest(unittest.TestCase):
    """Каталог голосов на экране настроек: размер и действие у каждой строки."""

    def test_size_in_largest_unit_below_1024(self):
        for size, text in ((900, "900 Б"), (2048, "2 КБ"), (128_774_318, "123 МБ"),
                           (1_610_612_736, "1.5 ГБ")):
            self.assertEqual(text, format_size(size), size)

    def test_row_action_installed_removes_missing_downloads(self):
        catalog = [CatalogVoice("a", 128_774_318, False), CatalogVoice("b", 2048, True)]
        self.assertEqual([CatalogRow("a", "123 МБ", False, "Скачать"),
                          CatalogRow("b", "2 КБ", True, "Удалить")], catalog_rows(catalog))



class WithServerTest(unittest.TestCase):
    """Список серверов экрана настроек: что получается после «Добавить»."""

    def test_valid_address_is_appended_without_spaces_around(self):
        self.assertEqual(["http://a:1", "http://b:2"], with_server(["http://a:1"], " http://b:2 "))

    def test_address_already_in_list_is_refused_as_listed(self):
        with self.assertRaisesRegex(ServerListed, "^http://a:1 уже в списке$"):
            with_server(["http://a:1"], " http://a:1 ")

    def test_bad_address_is_refused_with_reason(self):
        for text in ("", "a:1", "https://a:1", "http://a:1/x"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "нужен http://хост:порт"):
                with_server(["http://a:1"], text)

    def test_given_list_is_not_changed(self):
        servers = ["http://a:1"]
        with_server(servers, "http://b:2")
        self.assertEqual(["http://a:1"], servers)

if __name__ == "__main__":
    unittest.main()


class TextViewTest(unittest.TestCase):
    """Экран «Озвучка текста»: подписи и доступность по TextState."""

    @staticmethod
    def text(status: str, position_s: float = 0.0, length_s: float = 0.0) -> TextState:
        return TextState(status, position_s, length_s, "")

    def test_play_pause_label_per_status(self):
        for status, label in (("synthesizing", "⏸"), ("playing", "⏸"), ("paused", "⏵"),
                              ("stopped", "⏵"), ("error", "⏵"), ("empty", "⏵")):
            self.assertEqual(label, text_play_pause_label(self.text(status)), status)

    def test_play_enabled_unless_empty(self):
        for status in ("synthesizing", "playing", "paused", "stopped", "error"):
            self.assertTrue(text_play_enabled(self.text(status)), status)
        self.assertFalse(text_play_enabled(self.text("empty")))

    def test_position(self):
        self.assertEqual("1:05 / 1:02:05", text_position_label(self.text("playing", 65.0, 3725.0)))
