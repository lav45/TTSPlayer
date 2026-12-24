"""Окно плеера поверх подменённого контроллера — случаи для бэкенда GTK Broadway.

Запускает tests/test_window_gui.py: поднимает broadwayd и гоняет этот модуль в
подпроцессе с GDK_BACKEND=broadway без DISPLAY/WAYLAND_DISPLAY — на экран пользователя
ничего не попадает. Имя не test_*.py: discover модуль не подбирает. На настоящем
дисплее — только вручную, с TTS_PLAYER_GUI_TESTS=1. Значок XApp в тестах не создаётся,
запасной Gtk.StatusIcon — только в TrayFallbackTest.
"""
import tests  # noqa: F401 — окружение тестов (tests/__init__.py)
import locale
import os
import threading
import time
import unittest
from unittest import mock
from dataclasses import replace

if os.environ.get("GDK_BACKEND") != "broadway" and os.environ.get("TTS_PLAYER_GUI_TESTS") != "1":
    raise unittest.SkipTest("окно открывается только на GDK_BACKEND=broadway"
                            " (tests/test_window_gui.py) или с TTS_PLAYER_GUI_TESTS=1")

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from tts_player.settings_error import SettingsError  # noqa: E402
from tts_player.text_speaker import TextState  # noqa: E402
from tts_player.model import Message  # noqa: E402
from tts_player.player import PlayerState  # noqa: E402
from tts_player.player_settings import Prefs  # noqa: E402
from tts_player.sessions import Session  # noqa: E402
from tts_player.tts_client import CatalogVoice, TtsError, Voice  # noqa: E402
from tts_player.view import play_pause_label, position_label  # noqa: E402
from tts_player import window as window_module  # noqa: E402
from tts_player.window import (EMPTY_RANGE_S, SESSION_LINK, TEXT_PADDING, TRACK_DOWN, TRACK_UP,  # noqa: E402
                               PlayerWindow, TrayIcon, tray_click, tray_menu)

if not Gtk.init_check(None)[0]:
    raise RuntimeError("Gtk.init_check: дисплей недоступен")


SESSIONS = [Session("http://127.0.0.1:8737", "1dd2b064-b8fd-4c1e-9a77-000000000001", "TTSReader"),
            Session("http://127.0.0.1:8737", "abcdef12-0000-4000-8000-000000000002", "")]


def message(task: str) -> Message:
    return Message("http://127.0.0.1:8737", "s", 1, task_ids={task}, received_at=1_700_000_000.0,
                   project="p")


def state(status: str, current: Message | None, messages: list[Message],
          position_s: float = 0.0, sessions: tuple = (),
          active: str | None = None) -> PlayerState:
    length = 0.0 if current is None else 10.0
    return PlayerState(status, current, position_s, length, messages, False,
                       [10.0] * len(messages), list(sessions), active)


class FakePlayer:
    """Контракт Player для окна: state(), on_change и команды кнопок; вызовы записываются."""

    def __init__(self, snapshot: PlayerState) -> None:
        self.snapshot = snapshot
        self.calls: list[tuple] = []
        self.on_change = lambda st: None

    def state(self) -> PlayerState:
        return self.snapshot

    def change(self, snapshot: PlayerState) -> None:
        self.snapshot = snapshot
        self.on_change(snapshot)

    def toggle_play_pause(self) -> None:
        self.calls.append(("toggle_play_pause",))

    def stop(self) -> None:
        self.calls.append(("stop",))

    def apply_prefs(self, prefs: Prefs) -> None:
        """Как Player: настройки применены, окно получает новый снимок."""
        self.calls.append(("apply_prefs", prefs))
        self.change(replace(self.snapshot, autoplay=prefs.autoplay))

    def older(self) -> None:
        self.calls.append(("older",))

    def seek(self, position_s: float) -> None:
        self.calls.append(("seek", position_s))

    def play_message(self, message: Message) -> None:
        self.calls.append(("play_message", message))

    def select_session(self, session_id: str) -> None:
        self.calls.append(("select_session", session_id))

    def close_session(self) -> None:
        self.calls.append(("close_session",))

    def open_text(self) -> None:
        self.calls.append(("open_text",))

    def close_text(self) -> None:
        self.calls.append(("close_text",))

    def move_session(self, session_id: str, index: int) -> None:
        self.calls.append(("move_session", session_id, index))

    def remove_session(self, session_id: str) -> None:
        self.calls.append(("remove_session", session_id))


class FakeTts:
    """Контракт TtsClient для окна: voices() из потока окна ждёт answer() теста — до него
    список голосов не приходит; error — TtsError, которую бросит ответ. calls — запросы."""

    def __init__(self, voices: list[Voice]) -> None:
        self.voice_list = voices
        self.error: TtsError | None = None
        self.calls: list[str] = []
        self.catalog_list: list[CatalogVoice] = []
        self.catalog_error: TtsError | None = None
        self.catalog_calls = 0
        self.changes: list[tuple[str, str]] = []  # ("install" | "remove", id голоса)
        self.change_error: TtsError | None = None
        self._released = threading.Event()
        self._answered = threading.Event()
        self._catalog_answered = threading.Event()
        self._change_released = threading.Event()

    def voices(self) -> list[Voice]:
        self.calls.append("voices")
        self._released.wait(5)
        self._answered.set()
        if self.error is not None:
            raise self.error
        return self.voice_list

    def catalog(self) -> list[CatalogVoice]:
        self.catalog_calls += 1
        self._released.wait(5)
        self._catalog_answered.set()
        if self.catalog_error is not None:
            raise self.catalog_error
        return list(self.catalog_list)

    def install(self, voice_id: str) -> None:
        self.change("install", voice_id)
        self.set_installed(voice_id, True)

    def remove(self, voice_id: str) -> None:
        self.change("remove", voice_id)
        self.set_installed(voice_id, False)

    def change(self, command: str, voice_id: str) -> None:
        """Скачивание и удаление идут, пока тест не позовёт finish_change()."""
        self.changes.append((command, voice_id))
        self._change_released.wait(5)
        if self.change_error is not None:
            raise self.change_error

    def set_installed(self, voice_id: str, installed: bool) -> None:
        self.catalog_list = [replace(v, installed=installed) if v.id == voice_id else v
                             for v in self.catalog_list]
        self.voice_list = [v for v in self.voice_list if v.id != voice_id]
        if installed:
            self.voice_list.append(Voice(voice_id, 2, ["ru"]))

    def answer(self) -> None:
        """Ответ на запросы голосов и каталога дошёл до окна (потоки ответили, главный цикл их
        показал)."""
        self._released.set()
        self._answered.wait(5)
        self._catalog_answered.wait(5)
        settle()

    def finish_change(self) -> None:
        """Скачивание или удаление закончилось, его итог дошёл до окна."""
        self._change_released.set()
        settle()

    def release(self) -> None:
        self._released.set()
        self._change_released.set()


class FakePrefs:
    """Контракт PlayerSettings для окна: load() и save(); вызовы записываются.

    save_error — SettingsError, которую бросит save(); сохранённое становится загружаемым."""

    def __init__(self, loaded: Prefs) -> None:
        self.loaded = loaded
        self.save_error: SettingsError | None = None
        self.load_error: SettingsError | None = None  # SettingsError, которую бросит load()
        self.calls: list[tuple] = []

    def load(self) -> Prefs:
        self.calls.append(("load",))
        if self.load_error is not None:
            raise self.load_error
        return self.loaded

    def save(self, prefs: Prefs) -> None:
        self.calls.append(("save", prefs))
        if self.save_error is not None:
            raise self.save_error
        self.loaded = prefs


def text_state(status: str, position_s: float = 0.0, length_s: float = 0.0,
               error: str = "") -> TextState:
    return TextState(status, position_s, length_s, error)


class FakeTextSpeaker:
    """Контракт TextSpeaker для окна: state(), on_change и команды экрана «Озвучка текста»;
    вызовы записываются. toggle_play_pause из playing и synthesizing ставит paused, как
    настоящий, — окно видит паузу своего текста раньше команды главному плееру."""

    def __init__(self, snapshot: TextState | None = None) -> None:
        self.snapshot = snapshot or text_state("empty")
        self.calls: list[tuple] = []
        self.on_change = lambda st: None

    def state(self) -> TextState:
        return self.snapshot

    def change(self, snapshot: TextState) -> None:
        self.snapshot = snapshot
        self.on_change(snapshot)

    def set_text(self, text: str) -> None:
        self.calls.append(("set_text", text))

    def toggle_play_pause(self) -> None:
        self.calls.append(("toggle_play_pause",))
        if self.snapshot.status in ("playing", "synthesizing"):
            self.change(text_state("paused", self.snapshot.position_s, self.snapshot.length_s))

    def seek(self, position_s: float) -> None:
        self.calls.append(("seek", position_s))


def tts_voices() -> list[Voice]:
    return [Voice("aria", 10, ["ru", "en"]), Voice("supertonic-3", 10, ["ru", "en"])]


def fake_tts(case: unittest.TestCase) -> FakeTts:
    tts = FakeTts(tts_voices())
    case.addCleanup(tts.release)
    return tts


def css_classes(widget: Gtk.Widget) -> set[str]:
    context = widget.get_style_context()
    return {name for name in ("success", "error") if context.has_class(name)}


def icon_name(button: Gtk.Button) -> str:
    name, _size = button.get_image().get_icon_name()
    return name


def flush() -> None:
    while Gtk.events_pending():
        Gtk.main_iteration()


def settle() -> None:
    """Ответы фоновых потоков, пришедшие через GLib.idle_add, показаны."""
    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        flush()
        time.sleep(0.01)


class PlayerWindowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.a, self.b, self.c = message("a"), message("b"), message("c")
        # дерево: [0] открытая папка SESSIONS[0], [1-3] её дорожки a b c, [4] закрытая SESSIONS[1]
        self.player = FakePlayer(self.open_first(self.b))
        self.tts = fake_tts(self)
        self.prefs = FakePrefs(Prefs(tail=7))
        self.text = FakeTextSpeaker()
        self.window = PlayerWindow(self.player, self.prefs, self.text, self.tts)
        self.addCleanup(self.window.destroy)

    def test_synthesis_error_line_shown_while_state_has_it(self) -> None:
        w = self.window
        self.assertFalse(w.main_error.get_visible())
        self.player.change(replace(self.player.snapshot, error="нет связи с сервисом"))
        self.assertEqual((True, "нет связи с сервисом"),
                         (w.main_error.get_visible(), w.main_error.get_text()))
        self.assertEqual({"error"}, css_classes(w.main_error))
        self.player.change(replace(self.player.snapshot, error=""))
        self.assertFalse(w.main_error.get_visible())

    def open_first(self, current: Message | None, status: str = "playing",
                   messages: list[Message] | None = None, position_s: float = 3.0) -> PlayerState:
        messages = [self.a, self.b, self.c] if messages is None else messages
        return state(status, current, messages, position_s, sessions=SESSIONS,
                     active=SESSIONS[0].key)

    def test_play_pause_button_calls_player(self) -> None:
        self.player.calls.clear()
        self.window.play_pause_button.clicked()
        self.assertEqual([("toggle_play_pause",)], self.player.calls)

    def test_top_row_has_settings_and_text_only(self) -> None:
        w = self.window
        row = w.settings_button.get_parent()
        self.assertEqual([w.settings_button, w.text_button], row.get_children())
        self.assertFalse(hasattr(w, "clear_button"))

    def session_link(self, index: int) -> Gtk.EventBox:
        """Ссылка справа в строке папки."""
        box = self.row_box(index)
        links = [child for child in box.get_children() if child.get_name() == SESSION_LINK]
        self.assertEqual(1, len(links))
        self.assertEqual(Gtk.PackType.END, box.child_get_property(links[0], "pack-type"))
        return links[0]

    @staticmethod
    def link_text(link: Gtk.EventBox) -> str:
        return link.get_child().get_text()

    def click(self, link: Gtk.EventBox) -> None:
        """Настоящий щелчок левой в середину ссылки: нажатие и отпускание через главный цикл
        GTK, как от мыши, — до строки списка они дойти могут."""
        self.window.show_all()
        flush()
        allocation = link.get_allocation()
        pointer = Gdk.Display.get_default().get_default_seat().get_pointer()
        for kind in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.BUTTON_RELEASE):
            event = Gdk.Event.new(kind)
            event.button.window = link.get_window()
            event.button.button = Gdk.BUTTON_PRIMARY
            event.button.x = allocation.width / 2
            event.button.y = allocation.height / 2
            event.set_device(pointer)
            Gtk.main_do_event(event)
            flush()

    def test_every_session_has_remove_link_that_asks_first(self) -> None:
        """У открытой с сообщениями и у закрытой — одна ссылка «[ удалить ]»; щелчок только
        открывает подтверждение, папка не закрыта."""
        self.assertEqual(["[\u00a0удалить\u00a0]"] * 2,
                         [self.link_text(self.session_link(i)) for i in (0, 4)])
        link = self.session_link(0)
        self.assertEqual("Удалить сессию", link.get_tooltip_text())
        label = link.get_child()
        self.assertTrue(label.get_state_flags() & Gtk.StateFlags.LINK)  # цвет ссылки темы
        self.assertIsNone(label.get_attributes())  # без подчёркивания
        self.assertNotIn("<a", label.get_label())
        self.assertEqual(1.0, label.get_xalign())  # текст прижат к правому краю
        self.player.calls.clear()
        self.click(link)
        dialog = self.window.remove_dialog
        self.assertIsNotNone(dialog)
        self.addCleanup(dialog.destroy)
        self.assertEqual("Удалить сессию «TTSReader · 1dd2b064»?", dialog.get_property("text"))
        self.assertTrue(dialog.get_modal())
        self.assertIs(self.window, dialog.get_transient_for())
        self.assertEqual([], self.player.calls)

    def test_remove_confirmed_removes_session(self) -> None:
        self.click(self.session_link(4))
        self.player.calls.clear()
        self.window.remove_dialog.get_widget_for_response(Gtk.ResponseType.ACCEPT).clicked()
        self.assertEqual([("remove_session", SESSIONS[1].key)], self.player.calls)
        self.assertIsNone(self.window.remove_dialog)

    def test_remove_cancelled_or_closed_keeps_session(self) -> None:
        self.player.calls.clear()
        self.click(self.session_link(0))
        self.window.remove_dialog.get_widget_for_response(Gtk.ResponseType.CANCEL).clicked()
        self.click(self.session_link(0))
        self.window.remove_dialog.response(Gtk.ResponseType.DELETE_EVENT)  # Esc, крестик
        self.assertEqual([], self.player.calls)
        self.assertIsNone(self.window.remove_dialog)

    def test_remove_dialog_defaults_to_cancel(self) -> None:
        """Enter в окне — «Отмена»: случайное нажатие сессию не удаляет."""
        self.click(self.session_link(0))
        dialog = self.window.remove_dialog
        self.addCleanup(dialog.destroy)
        cancel = dialog.get_widget_for_response(Gtk.ResponseType.CANCEL)
        self.assertTrue(cancel.has_default())

    def test_session_link_does_not_make_folder_row_taller_than_track_row(self) -> None:
        self.window.show_all()
        flush()
        self.assertFalse(any(isinstance(c, Gtk.Button) for c in self.row_box(0).get_children()))
        self.assertEqual(self.row_box(1).get_preferred_height(),
                         self.row_box(0).get_preferred_height())

    def row_box(self, index: int) -> Gtk.Box:
        return self.window.tree.get_row_at_index(index).get_child()

    def texts(self, index: int) -> list[str]:
        return [child.get_text() for child in self.row_box(index).get_children()
                if isinstance(child, Gtk.Label)]

    def test_tree_shows_open_folder_then_its_tracks_then_closed_folder(self) -> None:
        w = self.window
        self.assertEqual(5, len(w.tree.get_children()))
        self.assertEqual(["▾", "TTSReader · 1dd2b064"], self.texts(0))
        self.assertEqual(["▸", "— · abcdef12"], self.texts(4))
        icons = [[child.get_icon_name()[0] for child in self.row_box(i).get_children()
                  if isinstance(child, Gtk.Image)] for i in (0, 4)]
        self.assertEqual([["folder-open-symbolic"], ["folder-symbolic"]], icons)
        title_open, title_closed = (self.row_box(i).get_children()[2] for i in (0, 4))
        self.assertIsNotNone(title_open.get_attributes())  # открытая — жирным
        self.assertIsNone(title_closed.get_attributes())

    def test_track_row_is_indented_title_then_time_and_duration_at_right(self) -> None:
        box = self.row_box(1)
        self.assertEqual(self.window.TRACK_INDENT, box.get_margin_start())
        self.assertEqual(4, self.row_box(0).get_margin_start())
        title, time_label, duration = box.get_children()
        self.assertTrue(box.query_child_packing(title)[0])  # заголовок забирает ширину
        for label in (time_label, duration):
            self.assertEqual(Gtk.PackType.END, box.child_get_property(label, "pack-type"))
        self.assertEqual(["0:10"], [duration.get_text()])
        self.assertRegex(time_label.get_text(), r"^\d\d:\d\d:\d\d$")
        self.assertNotIn(":", title.get_text().split()[0][:3])  # время не в заголовке

    def test_closed_folder_click_opens_its_session(self) -> None:
        self.player.calls.clear()
        self.window.tree.get_row_at_index(4).activate()
        self.assertEqual([("select_session", SESSIONS[1].key)], self.player.calls)

    def row_y(self, index: int) -> int:
        allocation = self.window.tree.get_row_at_index(index).get_allocation()
        return allocation.y + allocation.height // 2

    def drop_classes(self) -> list[tuple[int, set[str]]]:
        marks = [(i, {name for name in ("drop-above", "drop-below")
                      if row.get_style_context().has_class(name)})
                 for i, row in enumerate(self.window.tree.get_children())]
        return [(i, names) for i, names in marks if names]

    def visible_rows(self) -> list[int]:
        return [i for i, row in enumerate(self.window.tree.get_children()) if row.get_visible()]

    def pointer(self, kind: Gdk.EventType, y: float) -> None:
        """Событие мыши в дерево через обычную доставку GTK: и обработчики окна, и сам ListBox."""
        event = Gdk.Event.new(kind)
        tree_window = self.window.tree.get_window()
        event.any.window = tree_window
        if kind == Gdk.EventType.MOTION_NOTIFY:
            event.motion.y, event.motion.state = y, Gdk.ModifierType.BUTTON1_MASK
        else:
            event.button.y, event.button.button = y, 1
        event.set_device(tree_window.get_display().get_default_seat().get_pointer())
        self.window.tree.event(event)
        flush()

    def drag(self, start_y: float, *path: float) -> None:
        """Нажатие на start_y и движение по path; кнопка ещё зажата. Окно уже показано (shown):
        до показа у строк нет места."""
        self.player.calls.clear()
        self.pointer(Gdk.EventType.BUTTON_PRESS, start_y)
        for y in path:
            self.pointer(Gdk.EventType.MOTION_NOTIFY, y)

    def release(self, y: float) -> None:
        self.pointer(Gdk.EventType.BUTTON_RELEASE, y)

    def shown(self) -> None:
        self.window.show_all()
        flush()

    def test_small_move_is_click_not_drag(self) -> None:
        self.shown()
        self.drag(self.row_y(4), self.row_y(4) + 2)
        self.assertEqual([0, 1, 2, 3, 4], self.visible_rows())
        self.release(self.row_y(4) + 2)
        self.assertEqual([("select_session", SESSIONS[1].key)], self.player.calls)

    def test_taken_folder_leaves_list_bar_shows_place_and_release_moves_it(self) -> None:
        """Закрытую SESSIONS[1] (строка 4) ведут к верхнему краю открытой папки (строка 0): она
        уходит из списка, полоса над строкой 0; отпускание ставит её первой, без щелчка по строке."""
        self.shown()
        top = self.window.tree.get_row_at_index(0).get_allocation().y + 1
        self.drag(self.row_y(4), self.row_y(4) - 20, top)
        self.assertEqual([0, 1, 2, 3], self.visible_rows())
        self.assertEqual([(0, {"drop-above"})], self.drop_classes())
        self.release(top)
        self.assertEqual([("move_session", SESSIONS[1].key, 0)], self.player.calls)
        self.assertEqual(([0, 1, 2, 3, 4], []), (self.visible_rows(), self.drop_classes()))

    def test_open_folder_leaves_with_tracks_and_goes_below_last(self) -> None:
        self.shown()
        self.drag(self.row_y(0), self.row_y(0) + 30, 100000)
        self.assertEqual([4], self.visible_rows())
        self.assertEqual([(4, {"drop-below"})], self.drop_classes())
        self.release(100000)
        self.assertEqual([("move_session", SESSIONS[0].key, 1)], self.player.calls)

    def test_escape_cancels_drag(self) -> None:
        self.shown()
        self.drag(self.row_y(4), 0)
        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        event.key.keyval = Gdk.KEY_Escape
        self.assertTrue(self.window._on_key_press(self.window, event.key))
        self.assertEqual(([0, 1, 2, 3, 4], []), (self.visible_rows(), self.drop_classes()))
        self.release(0)
        self.assertEqual([], self.player.calls)

    def test_open_folder_click_closes_it(self) -> None:
        self.player.calls.clear()
        self.window.tree.get_row_at_index(0).activate()
        self.assertEqual([("close_session",)], self.player.calls)

    def test_all_closed_shows_only_folders(self) -> None:
        self.player.change(state("idle", None, [], sessions=SESSIONS))
        self.assertEqual(["▸", "▸"], [self.texts(i)[0] for i in (0, 1)])
        self.assertEqual(2, len(self.window.tree.get_children()))

    def test_no_sessions_empty_tree(self) -> None:
        w = self.window
        self.player.change(state("idle", None, []))
        self.assertEqual([], w.tree.get_children())

    def test_tree_rebuilds_only_on_change(self) -> None:
        w = self.window
        row = w.tree.get_row_at_index(0)
        self.player.change(self.open_first(self.b, position_s=4.0))
        self.assertIs(row, w.tree.get_row_at_index(0))
        self.player.change(self.open_first(self.c))
        self.assertIsNot(row, w.tree.get_row_at_index(0))

    def test_track_click_selects_that_message(self) -> None:
        w = self.window
        self.assertTrue(w.tree.get_activate_on_single_click())
        w.tree.get_row_at_index(2).activate()
        self.assertEqual(1, len(self.player.calls))
        name, played = self.player.calls[0]
        self.assertEqual("play_message", name)
        self.assertIs(self.b, played)

    def test_track_click_after_rebuild_uses_new_snapshot(self) -> None:
        w = self.window
        self.player.change(self.open_first(self.b, messages=[self.c, self.a, self.b]))
        w.tree.emit("row-activated", w.tree.get_row_at_index(1))
        self.assertEqual(1, len(self.player.calls))
        self.assertIs(self.c, self.player.calls[0][1])

    def test_track_click_with_equal_rows_uses_latest_message_objects(self) -> None:
        w = self.window
        a2, b2, c2 = message("a"), message("b"), message("c")
        self.player.change(self.open_first(b2, messages=[a2, b2, c2], position_s=4.0))
        row = w.tree.get_row_at_index(3)
        self.player.change(self.open_first(b2, messages=[a2, b2, c2], position_s=4.0))
        self.assertIs(row, w.tree.get_row_at_index(3))  # строки равны: без перестройки
        w.tree.get_row_at_index(3).activate()
        self.assertIs(c2, self.player.calls[0][1])

    def focused_index(self) -> int | None:
        row = self.window.tree.get_focus_child()
        return None if row is None else row.get_index()

    def focus_row(self, index: int) -> None:
        self.window.show_all()
        flush()
        self.window.tree.get_row_at_index(index).grab_focus()
        flush()
        self.assertEqual(index, self.focused_index())

    def test_rebuild_keeps_keyboard_focus_on_current_track(self) -> None:
        self.focus_row(1)
        self.player.change(self.open_first(self.c, position_s=0.0))  # клик: текущим стало c
        flush()
        self.assertEqual(3, self.focused_index())

    def test_rebuild_without_current_focuses_open_folder(self) -> None:
        self.focus_row(2)
        self.player.change(self.open_first(None, status="idle"))
        flush()
        self.assertEqual(0, self.focused_index())

    def test_rebuild_after_opening_other_folder_focuses_it(self) -> None:
        self.focus_row(4)
        self.player.change(state("idle", None, [], sessions=SESSIONS, active=SESSIONS[1].key))
        flush()
        self.assertEqual(1, self.focused_index())

    def test_rebuild_all_closed_keeps_same_index(self) -> None:
        self.focus_row(4)
        self.player.change(state("idle", None, [], sessions=SESSIONS))
        flush()
        self.assertEqual(1, self.focused_index())  # не дальше последней строки

    def test_rebuild_does_not_steal_focus_from_elsewhere(self) -> None:
        w = self.window
        w.show_all()
        flush()
        w.play_pause_button.grab_focus()
        flush()
        self.player.change(self.open_first(self.c, position_s=0.0))
        flush()
        self.assertIsNone(self.focused_index())

    def test_user_slider_change_seeks(self) -> None:
        self.window.scale.emit("change-value", Gtk.ScrollType.JUMP, 7.0)
        self.assertEqual([("seek", 7.0)], self.player.calls)

    def test_drag_seeks_once_on_release_with_dragged_value(self) -> None:
        w = self.window
        w.slider.press()
        w.scale.emit("change-value", Gtk.ScrollType.JUMP, 4.0)
        w.scale.emit("change-value", Gtk.ScrollType.JUMP, 6.0)
        self.assertEqual([], self.player.calls)
        w.slider.release()
        self.assertEqual([("seek", 6.0)], self.player.calls)

    def test_slider_without_current_stays_drawn_disabled_at_start(self) -> None:
        """Текущего нет (⏹, конец последней): ползунок не пропадает — серый, бегунок в начале."""
        self.player.change(state("playing", self.b, [self.a, self.b, self.c], 8.0))
        self.player.change(state("idle", None, [self.a, self.b, self.c], 0.0))
        w = self.window
        self.assertEqual((False, 0.0, EMPTY_RANGE_S),
                         (w.scale.get_sensitive(), w.scale.get_value(),
                          w.scale.get_adjustment().get_upper()))

    def test_click_without_movement_does_not_seek(self) -> None:
        w = self.window
        w.slider.press()
        w.slider.release()
        self.assertEqual([], self.player.calls)

    def test_lost_release_does_not_freeze_slider(self) -> None:
        w = self.window
        w.slider.press()
        w.scale.emit("change-value", Gtk.ScrollType.JUMP, 4.0)
        w.scale.emit("grab-broken-event", Gdk.Event.new(Gdk.EventType.GRAB_BROKEN))
        self.player.change(state("playing", self.b, [self.a, self.b, self.c], 8.0))
        self.assertEqual(8.0, w.scale.get_value())
        w.slider.release()
        self.assertEqual([], self.player.calls)

    def test_refresh_timer_only_while_visible(self) -> None:
        self.assertFalse(self.window.refreshing)
        self.window.show_all()
        flush()
        self.assertTrue(self.window.refreshing)
        self.window.hide()
        flush()
        self.assertFalse(self.window.refreshing)

    def test_state_change_updates_widgets_without_seek(self) -> None:
        snapshot = state("paused", self.c, [self.a, self.b, self.c], 5.0)
        self.player.change(snapshot)
        w = self.window
        self.assertEqual([], self.player.calls)
        self.assertEqual(5.0, w.scale.get_value())
        self.assertEqual(position_label(snapshot), w.position_label_widget.get_text())
        self.assertEqual(play_pause_label(snapshot), w.play_pause_button.get_label())

    def test_transport_row_is_position_left_then_stop_play_pause_autoplay_right(self) -> None:
        """Кнопок ⏮/⏭ нет (2026-10-10, ими не пользовались): в ряду время, ⏹, play/pause и ⏩
        автовоспроизведения — последней справа."""
        w = self.window
        row = w.play_pause_button.get_parent()
        self.assertEqual([w.position_label_widget, w.stop_button, w.play_pause_button,
                          w.autoplay_button], row.get_children())
        self.assertEqual(Gtk.PackType.START,
                         row.child_get_property(w.position_label_widget, "pack-type"))
        for button in (w.autoplay_button, w.play_pause_button, w.stop_button):
            self.assertEqual(Gtk.PackType.END, row.child_get_property(button, "pack-type"))
        self.assertEqual("⏹", w.stop_button.get_label())
        for name in ("pause_button", "play_stop_button", "prev_button", "next_button"):
            self.assertFalse(hasattr(w, name), name)

    def test_autoplay_button_icon_tooltip_and_initial_position(self) -> None:
        w = self.window
        self.assertIsInstance(w.autoplay_button, Gtk.ToggleButton)
        self.assertEqual("media-seek-forward-symbolic", w.autoplay_button.get_image().get_icon_name()[0])
        self.assertEqual("Автовоспроизведение: новые чаты и чат, где пишут, открываются и звучат сами",
                         w.autoplay_button.get_tooltip_text())
        self.assertTrue(w.autoplay_button.get_active())  # PlayerState.autoplay по умолчанию True

    def test_autoplay_click_saves_flipped_prefs_then_applies_same(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7)
        w.autoplay_button.clicked()
        expected = Prefs(tail=7, autoplay=False)
        self.assertEqual([("load",), ("save", expected)], self.prefs.calls)
        self.assertEqual([("apply_prefs", expected)], self.player.calls)
        self.assertFalse(w.autoplay_button.get_active())

    def test_autoplay_save_error_warns_once_and_still_applies(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7)
        self.prefs.save_error = SettingsError("settings.json не записан")
        with self.assertLogs("tts_player.window", level="WARNING") as logs:
            w.autoplay_button.clicked()
        self.assertEqual(1, len(logs.records))
        self.assertIn("settings.json не записан", logs.output[0])
        self.assertEqual([("apply_prefs", Prefs(tail=7, autoplay=False))], self.player.calls)
        self.assertFalse(w.autoplay_button.get_active())

    def test_on_change_moves_autoplay_button_without_save_or_apply(self) -> None:
        w = self.window
        self.prefs.calls.clear()
        self.player.change(replace(self.player.snapshot, autoplay=False))
        self.assertFalse(w.autoplay_button.get_active())
        self.player.change(replace(self.player.snapshot, autoplay=True))
        self.assertTrue(w.autoplay_button.get_active())
        self.assertEqual([], self.prefs.calls)
        self.assertEqual([], self.player.calls)

    def test_settings_save_passes_autoplay_from_button(self) -> None:
        w = self.window
        self.player.change(replace(self.player.snapshot, autoplay=False))
        w.settings_button.clicked()
        w.save_button.clicked()
        self.assertEqual(Prefs(tail=7, autoplay=False), self.prefs.calls[-1][1])

    def message_list(self) -> Gtk.ScrolledWindow:
        scrolled = self.window.tree.get_parent()
        while not isinstance(scrolled, Gtk.ScrolledWindow):  # ListBox в ScrolledWindow через Viewport
            scrolled = scrolled.get_parent()
        return scrolled

    def test_scroll_to_top_of_list_does_not_ask_older_messages(self) -> None:
        """Страницу назад просит ▲, а не прокрутка списка."""
        self.message_list().emit("edge-reached", Gtk.PositionType.TOP)
        self.assertEqual([], self.player.calls)

    def arrow(self, name: str) -> Gtk.EventBox:
        """Стрелка колонки справа от списка."""
        slots = self.window.track_bar.get_children()
        return next(link for slot in slots if isinstance(slot, Gtk.Box)
                    for link in slot.get_children() if link.get_name() == name)

    def track_titles(self) -> list[str]:
        return [self.texts(i)[0] for i in range(1, len(self.window.tree.get_children()) - 1)]  # без закрытой папки

    def test_open_folder_shows_tail_tracks_and_arrows_move_window_by_one(self) -> None:
        messages = [replace(message(str(i)), text=f"m{i}") for i in range(7)]
        self.player.change(replace(self.open_first(None, "idle", messages), tail=3, older=True))
        flush()
        self.assertEqual(["m4", "m5", "m6"], self.track_titles())
        up, down = self.arrow(TRACK_UP), self.arrow(TRACK_DOWN)
        self.assertEqual((True, False), (up.get_child().get_sensitive(), down.get_child().get_sensitive()))
        self.player.calls.clear()
        self.click(down)  # недоступная — ничего
        self.assertEqual(["m4", "m5", "m6"], self.track_titles())
        self.click(self.arrow(TRACK_UP))
        self.assertEqual(["m3", "m4", "m5"], self.track_titles())
        self.assertTrue(self.arrow(TRACK_DOWN).get_child().get_sensitive())
        for _ in range(3):
            self.click(self.arrow(TRACK_UP))
        self.assertEqual(["m0", "m1", "m2"], self.track_titles())
        self.assertEqual([], self.player.calls)
        self.click(self.arrow(TRACK_UP))  # у верхнего края — страница назад
        self.assertEqual([("older",)], self.player.calls)
        self.click(self.arrow(TRACK_DOWN))
        self.assertEqual(["m1", "m2", "m3"], self.track_titles())
        self.assertEqual(("hidden", "shown", "shown", "shown", "hidden", "hidden", "hidden"),
                         self.window.shown_bar.dots)

    def test_arrows_right_of_list_not_in_folder_row(self) -> None:
        names = [child.get_name() for i in (0, 4) for child in self.row_box(i).get_children()]
        self.assertNotIn(TRACK_UP, names)
        self.assertNotIn(TRACK_DOWN, names)
        area = self.window.track_bar.get_parent()
        self.assertEqual(self.message_list(), area.get_children()[0])
        self.assertEqual([self.window.track_bar], area.get_children()[1:])

    def test_arrows_disabled_while_whole_session_fits_window(self) -> None:
        messages = [replace(message(str(i)), text=f"m{i}") for i in range(3)]
        self.player.change(replace(self.open_first(messages[2], "playing", messages), tail=3, older=False))
        flush()
        self.assertEqual((False, False), (self.arrow(TRACK_UP).get_child().get_sensitive(),
                                          self.arrow(TRACK_DOWN).get_child().get_sensitive()))
        self.assertEqual(("shown", "shown", "current"), self.window.shown_bar.dots)

    def test_queue_trimmed_to_tail_up_asks_older_page(self) -> None:
        """Очередь держит хвост (3 из 3), на сервере есть страницы назад: ▲ доступна и просит страницу."""
        messages = [replace(message(str(i)), text=f"m{i}") for i in range(3)]
        self.player.change(replace(self.open_first(None, "idle", messages), tail=3, older=True))
        flush()
        self.assertTrue(self.arrow(TRACK_UP).get_child().get_sensitive())
        self.player.calls.clear()
        self.click(self.arrow(TRACK_UP))
        self.assertEqual([("older",)], self.player.calls)

    def test_no_open_folder_arrows_disabled_no_dots(self) -> None:
        self.player.change(state("idle", None, [], sessions=SESSIONS))
        self.assertEqual((False, False), (self.arrow(TRACK_UP).get_child().get_sensitive(),
                                          self.arrow(TRACK_DOWN).get_child().get_sensitive()))
        self.assertEqual((), self.window.shown_bar.dots)

    def test_main_screen_order_top_to_bottom(self) -> None:
        w = self.window
        main = w.stack.get_child_by_name("main")
        tools = w.settings_button.get_parent()
        area = w.track_bar.get_parent()  # список и справа колонка ▲ точки ▼
        transport = w.play_pause_button.get_parent()
        self.assertEqual([tools, area, w.scale, w.main_error, transport], main.get_children())
        self.assertTrue(main.child_get_property(area, "expand"))

    def test_play_pause_label_and_sensitivity_per_state(self) -> None:
        w = self.window
        heard = message("h")
        heard.heard = True
        cases = (
            (state("playing", self.a, [self.a]), "⏸", True),
            (state("paused", self.a, [self.a]), "⏵", True),
            (state("stopped", self.a, [self.a]), "⏵", True),
            (state("idle", None, []), "⏵", False),
            (state("idle", None, [heard, self.b]), "⏵", True),
        )
        for snapshot, label, enabled in cases:
            self.player.change(snapshot)
            self.assertEqual(label, w.play_pause_button.get_label(), snapshot.status)
            self.assertEqual(enabled, w.play_pause_button.get_sensitive(), snapshot.status)

    def test_stop_button_sensitive_with_current_and_click_stops(self) -> None:
        w = self.window
        self.player.change(state("idle", None, [self.a]))
        self.assertFalse(w.stop_button.get_sensitive())
        self.player.change(state("paused", self.a, [self.a]))
        self.assertTrue(w.stop_button.get_sensitive())
        w.stop_button.clicked()
        self.assertEqual([("stop",)], self.player.calls)

    def test_close_hides_window(self) -> None:
        self.window.show_all()
        flush()
        self.window.close()  # delete-event, как от кнопки закрытия заголовка
        flush()
        self.assertFalse(self.window.get_visible())
        self.assertIsNotNone(self.window.get_window(), "окно спрятано, а не уничтожено")


class SettingsScreenTest(unittest.TestCase):
    def setUp(self) -> None:
        self.player = FakePlayer(state("stopped", None, []))
        self.tts = fake_tts(self)
        self.prefs = FakePrefs(Prefs(tail=7))
        self.text = FakeTextSpeaker()
        self.window = PlayerWindow(self.player, self.prefs, self.text, self.tts)
        self.addCleanup(self.window.destroy)

    def open_settings(self) -> None:
        """Экран настроек открыт, голоса TTS сервиса пришли."""
        self.window.settings_button.clicked()
        self.tts.answer()

    def test_default_size_is_users_stretched_size(self) -> None:
        self.assertEqual((661, 506), self.window.get_default_size())

    def test_window_icon_is_tray_icon(self) -> None:
        self.assertEqual("audio-x-generic", self.window.get_icon_name())

    def test_icon_buttons_without_text_first_in_one_row(self) -> None:
        w = self.window
        button = w.settings_button
        self.assertFalse(button.get_label())
        self.assertEqual("emblem-system-symbolic", icon_name(button))
        self.assertEqual("Настройки", button.get_tooltip_text())
        row = button.get_parent()
        self.assertEqual(Gtk.Orientation.HORIZONTAL, row.get_orientation())
        self.assertIs(button, row.get_children()[0])
        self.assertEqual(Gtk.PackType.START, row.child_get_property(button, "pack-type"))

    def test_main_screen_at_start(self) -> None:
        self.assertEqual("main", self.window.stack.get_visible_child_name())
        self.assertEqual([], self.tts.calls)

    def test_settings_button_opens_settings_with_loaded_values(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, voice="supertonic-3", speed=1.5)
        w.settings_button.clicked()
        self.assertEqual("settings", w.stack.get_visible_child_name())
        self.assertEqual(["supertonic-3"], [row[0] for row in w.voice_combo.get_model()])
        self.tts.answer()
        self.assertEqual(["voices"], self.tts.calls)
        model = w.voice_combo.get_model()
        self.assertEqual(["aria", "supertonic-3"], [row[0] for row in model])
        self.assertEqual("supertonic-3", w.voice_combo.get_active_id())
        self.assertEqual(1.5, w.speed_spin.get_value())
        for widget in (w.voice_combo, w.speed_spin, w.tail_spin, w.save_button):
            self.assertTrue(widget.get_sensitive())
        self.assertEqual(7, w.tail_spin.get_value_as_int())
        self.assertFalse(w.settings_status.get_visible())
        self.assertEqual("Сохранить", w.save_button.get_label())
        self.assertEqual(icon_name(w.back_button), "go-previous-symbolic")

    def test_save_button_at_bottom_right_above_status(self) -> None:
        """«Сохранить» — у нижнего края экрана настроек справа: форма занимает всю высоту,
        ряд кнопки прижат к её низу, кнопка — к правому краю ряда."""
        w = self.window
        actions = w.save_button.get_parent()
        form = actions.get_parent()
        screen = form.get_parent()
        self.assertEqual(Gtk.PackType.END, actions.child_get_property(w.save_button, "pack-type"))
        self.assertEqual(Gtk.PackType.END, form.child_get_property(actions, "pack-type"))
        self.assertTrue(screen.child_get_property(form, "expand"))
        self.assertTrue(screen.child_get_property(form, "fill"))
        self.assertEqual(Gtk.PackType.END, screen.child_get_property(w.settings_status, "pack-type"))

    def test_speed_spin_range(self) -> None:
        spin = self.window.speed_spin
        self.assertEqual((0.5, 4.0), tuple(spin.get_range()))
        self.assertEqual(0.1, round(spin.get_increments()[0], 6))
        self.assertEqual(2, spin.get_digits())

    def saved_voice(self) -> tuple[str, float]:
        prefs = self.prefs.calls[-1][1]
        return prefs.voice, prefs.speed

    def test_save_keeps_two_decimal_speed_untouched(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, speed=1.25)
        w.settings_button.clicked()
        w.speed_spin.update()  # то же, что потеря фокуса: значение заново из текста
        w.save_button.clicked()
        self.assertEqual(("supertonic-3", 1.25), self.saved_voice())

    def test_save_rounds_spin_arrow_float_noise(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, speed=1.8)
        w.settings_button.clicked()
        w.speed_spin.spin(Gtk.SpinType.STEP_FORWARD, 0.1)
        w.save_button.clicked()
        self.assertEqual(("supertonic-3", 1.9), self.saved_voice())

    def test_save_takes_typed_text_without_focus_loss(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.speed_spin.set_text(locale.format_string("%.1f", 2.7))  # разделитель — по локали
        w.save_button.clicked()
        self.assertEqual(("supertonic-3", 2.7), self.saved_voice())

    def test_long_voice_description_does_not_widen_window(self) -> None:
        w = self.window
        self.tts.voice_list = [Voice("очень-длинное-имя-голоса-" * 10, 1, ["ru"])]
        self.open_settings()
        w.show_all()
        flush()
        minimum, _natural = w.get_preferred_width()
        self.assertLessEqual(minimum, 420)

    def test_speaker_and_language_come_from_chosen_voice(self) -> None:
        w = self.window
        self.tts.voice_list = [Voice("aria", 3, ["ru"]), Voice("bella", 5, ["ru", "en"])]
        self.prefs.loaded = Prefs(tail=7, voice="aria", speaker=2, lang="ru")
        w.settings_button.clicked()
        self.assertEqual((["2"], "2", ["ru"], "ru"), self.speaker_and_lang())  # до ответа — из файла
        self.tts.answer()
        self.assertEqual((["0", "1", "2"], "2", ["ru"], "ru"), self.speaker_and_lang())
        w.voice_combo.set_active_id("bella")
        self.assertEqual((["0", "1", "2", "3", "4"], "2", ["ru", "en"], "ru"), self.speaker_and_lang())
        w.lang_combo.set_active_id("en")
        w.voice_combo.set_active_id("aria")
        self.assertEqual((["0", "1", "2"], "2", ["ru"], "ru"), self.speaker_and_lang())

    def speaker_and_lang(self) -> tuple[list[str], str, list[str], str]:
        w = self.window
        return ([row[0] for row in w.speaker_combo.get_model()], w.speaker_combo.get_active_id(),
                [row[0] for row in w.lang_combo.get_model()], w.lang_combo.get_active_id())

    def test_save_writes_chosen_voice_speaker_and_language(self) -> None:
        w = self.window
        self.tts.voice_list = [Voice("aria", 3, ["ru"]), Voice("bella", 5, ["ru", "en"])]
        self.open_settings()
        w.voice_combo.set_active_id("bella")
        w.speaker_combo.set_active_id("4")
        w.lang_combo.set_active_id("en")
        w.save_button.clicked()
        saved = self.prefs.calls[-1][1]
        self.assertEqual(("bella", 4, "en"), (saved.voice, saved.speaker, saved.lang))

    def test_voice_missing_from_service_takes_speaker_and_language_of_first(self) -> None:
        self.tts.voice_list = [Voice("aria", 3, ["en", "ru"])]
        self.prefs.loaded = Prefs(tail=7, voice="удалённый", speaker=7, lang="ko")
        self.open_settings()
        self.assertEqual((["0", "1", "2"], "0", ["en", "ru"], "en"), self.speaker_and_lang())

    CATALOG = [CatalogVoice("aria", 128_774_318, True), CatalogVoice("bella", 2048, False)]

    def catalog_view(self) -> list[tuple[str, str, bool]]:
        """Строки каталога: (подпись, надпись кнопки, кнопка доступна)."""
        view = []
        for row in self.window.catalog_box.get_children():
            label, button = row.get_child().get_children()
            view.append((label.get_text(), button.get_label(), button.get_sensitive()))
        return view

    def catalog_button(self, voice_id: str) -> Gtk.Button:
        index = [v.id for v in self.CATALOG].index(voice_id)
        return self.window.catalog_box.get_children()[index].get_child().get_children()[1]

    def test_catalog_lists_voices_with_size_and_action(self) -> None:
        self.tts.catalog_list = list(self.CATALOG)
        self.window.settings_button.clicked()
        self.assertEqual([], self.catalog_view())  # до ответа каталога нет
        self.tts.answer()
        self.assertEqual([("aria · 123 МБ", "Удалить", True), ("bella · 2 КБ", "Скачать", True)],
                         self.catalog_view())
        self.assertEqual(1, self.tts.catalog_calls)

    def test_download_runs_in_background_then_voice_is_in_list(self) -> None:
        w = self.window
        self.tts.catalog_list = list(self.CATALOG)
        self.open_settings()
        self.catalog_button("bella").clicked()  # возвращает, пока скачивание идёт
        flush()
        self.assertEqual([("install", "bella")], self.tts.changes)
        self.assertEqual([("aria · 123 МБ", "Удалить", True), ("bella · 2 КБ", "Скачивается…", False)],
                         self.catalog_view())
        w.speed_spin.set_value(2.0)  # окно отзывается, пока идёт скачивание
        self.assertEqual(2.0, w.speed_spin.get_value())
        self.tts.finish_change()
        self.assertEqual([("aria · 123 МБ", "Удалить", True), ("bella · 2 КБ", "Удалить", True)],
                         self.catalog_view())
        self.assertEqual(["aria", "supertonic-3", "bella"],
                         [row[0] for row in w.voice_combo.get_model()])
        self.assertEqual("supertonic-3", w.voice_combo.get_active_id())
        self.assertEqual("Голос «bella» скачан", w.settings_status.get_text())
        self.assertEqual({"success"}, css_classes(w.settings_status))
        self.assertNotIn("save", [call[0] for call in self.prefs.calls], "голос настроек есть — выбор остаётся")

    def test_download_becomes_player_voice_when_settings_voice_is_missing(self) -> None:
        """Голоса настроек нет в сервисе (установщик голос не скачал): скачанный становится голосом плеера — в файле
        и в плеере; говорящий и язык — его (pick_voice)."""
        w = self.window
        self.tts.catalog_list = list(self.CATALOG)
        self.tts.voice_list = []
        self.prefs.loaded = Prefs(tail=7, speaker=3)
        self.open_settings()
        self.catalog_button("bella").clicked()
        self.tts.finish_change()
        saved = self.prefs.loaded
        self.assertEqual(("bella", 0, "ru", 7), (saved.voice, saved.speaker, saved.lang, saved.tail))
        self.assertIn(("apply_prefs", saved), self.player.calls)
        self.assertEqual("bella", w.voice_combo.get_active_id())
        self.assertEqual("Голос «bella» скачан", w.settings_status.get_text())

    def test_download_failure_shows_reason_and_returns_button(self) -> None:
        self.tts.catalog_list = list(self.CATALOG)
        self.open_settings()
        self.tts.change_error = TtsError("GitHub недоступен")
        self.catalog_button("bella").clicked()
        self.tts.finish_change()
        self.assertEqual("Голос «bella» не скачан: GitHub недоступен",
                         self.window.settings_status.get_text())
        self.assertEqual({"error"}, css_classes(self.window.settings_status))
        self.assertEqual(("Скачать", True), self.catalog_view()[1][1:])

    def test_remove_asks_confirmation_then_removes_in_background(self) -> None:
        w = self.window
        self.tts.catalog_list = list(self.CATALOG)
        self.tts.voice_list = [Voice("aria", 2, ["ru"]), Voice("cora", 2, ["ru"])]
        self.open_settings()
        self.catalog_button("aria").clicked()
        dialog = w.remove_dialog
        self.addCleanup(dialog.destroy)
        self.assertEqual("Удалить голос «aria»?", dialog.get_property("text"))
        self.assertEqual([], self.tts.changes)
        dialog.get_widget_for_response(Gtk.ResponseType.ACCEPT).clicked()
        self.assertIsNone(w.remove_dialog)
        self.tts.finish_change()
        self.assertEqual([("remove", "aria")], self.tts.changes)
        self.assertEqual(["cora"], [row[0] for row in w.voice_combo.get_model()])
        self.assertEqual(("Скачать", True), self.catalog_view()[0][1:])

    def test_change_finishes_when_settings_file_became_unreadable(self) -> None:
        """Итог скачивания не читает файл настроек: голоса и каталог запрашиваются заново."""
        w = self.window
        self.tts.catalog_list = list(self.CATALOG)
        self.open_settings()
        self.catalog_button("bella").clicked()
        self.prefs.load_error = SettingsError("settings.json повреждён")
        self.tts.finish_change()
        self.assertEqual("Голос «bella» скачан", w.settings_status.get_text())
        self.assertEqual(("Удалить", True), self.catalog_view()[1][1:])
        self.assertIn("bella", [row[0] for row in w.voice_combo.get_model()])

    def test_removing_selected_voice_says_first_available_sounds_without_error(self) -> None:
        w = self.window
        self.tts.catalog_list = list(self.CATALOG)
        self.tts.voice_list = [Voice("aria", 2, ["ru"]), Voice("cora", 2, ["ru"])]
        self.prefs.loaded = Prefs(tail=7, voice="aria")
        self.open_settings()
        self.catalog_button("aria").clicked()
        w.remove_dialog.get_widget_for_response(Gtk.ResponseType.ACCEPT).clicked()
        self.tts.finish_change()
        self.assertEqual("Голос «aria» удалён — звучит «cora»", w.settings_status.get_text())
        self.assertEqual(set(), css_classes(w.settings_status))
        self.assertEqual("cora", w.voice_combo.get_active_id())

    def test_unexpected_failure_of_change_frees_button_and_shows_reason(self) -> None:
        self.tts.catalog_list = list(self.CATALOG)
        self.open_settings()
        self.tts.change_error = RuntimeError("сбой записи")
        self.catalog_button("bella").clicked()
        self.tts.finish_change()
        self.assertEqual(("Скачать", True), self.catalog_view()[1][1:])
        self.assertIn("сбой записи", self.window.settings_status.get_text())
        self.assertEqual({"error"}, css_classes(self.window.settings_status))

    def test_remove_cancelled_removes_nothing(self) -> None:
        self.tts.catalog_list = list(self.CATALOG)
        self.open_settings()
        self.catalog_button("aria").clicked()
        dialog = self.window.remove_dialog
        self.addCleanup(dialog.destroy)
        self.assertTrue(dialog.get_widget_for_response(Gtk.ResponseType.CANCEL).has_default())
        dialog.get_widget_for_response(Gtk.ResponseType.CANCEL).clicked()
        self.tts.finish_change()
        self.assertEqual([], self.tts.changes)

    def test_catalog_error_shows_reason_and_rest_works(self) -> None:
        w = self.window
        self.tts.catalog_error = TtsError("GitHub: 502")
        self.open_settings()
        self.assertEqual("Каталог голосов не получен: GitHub: 502", w.settings_status.get_text())
        self.assertEqual({"error"}, css_classes(w.settings_status))
        self.assertEqual([], self.catalog_view())
        self.assertEqual(["aria", "supertonic-3"], [row[0] for row in w.voice_combo.get_model()])
        w.save_button.clicked()
        self.assertEqual("Настройки сохранены", w.settings_status.get_text())

    def test_long_catalog_voice_id_does_not_widen_window(self) -> None:
        w = self.window
        self.tts.catalog_list = [CatalogVoice("очень-длинный-id-голоса-" * 10, 1, False)]
        self.open_settings()
        w.show_all()
        flush()
        minimum, _natural = w.get_preferred_width()
        self.assertLessEqual(minimum, 420)

    def test_reopen_reloads_without_duplicating_voices(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.back_button.clicked()
        w.settings_button.clicked()
        self.assertEqual(1, len(w.voice_combo.get_model()))  # до ответа — голос настроек
        self.tts.answer()
        self.assertEqual(2, len(w.voice_combo.get_model()))
        self.assertEqual(["voices", "voices"], self.tts.calls)

    def test_tail_spin_range(self) -> None:
        spin = self.window.tail_spin
        self.assertEqual((1.0, 20.0), tuple(spin.get_range()))
        self.assertEqual(1.0, spin.get_increments()[0])
        self.assertEqual(0, spin.get_digits())

    def test_tail_spin_reloaded_on_each_open(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.tail_spin.set_value(3)
        w.back_button.clicked()
        self.prefs.loaded = Prefs(tail=12)
        w.settings_button.clicked()
        self.assertEqual(12, w.tail_spin.get_value_as_int())

    def test_pause_others_check_below_tail_and_reloaded_on_each_open(self) -> None:
        w = self.window
        self.assertIsInstance(w.pause_others_check, Gtk.CheckButton)
        self.assertEqual("Ставить другие плееры на паузу",
                         w.pause_others_check.get_label())
        grid = w.tail_spin.get_parent()
        self.assertIs(grid, w.pause_others_check.get_parent())
        tail_top = grid.child_get_property(w.tail_spin, "top-attach")
        check_top = grid.child_get_property(w.pause_others_check, "top-attach")
        self.assertEqual(tail_top + 1, check_top)
        self.assertEqual(2, grid.child_get_property(w.pause_others_check, "width"))
        self.prefs.loaded = Prefs(tail=7, pause_others=False)
        w.settings_button.clicked()
        self.assertFalse(w.pause_others_check.get_active())
        w.pause_others_check.set_active(True)
        w.back_button.clicked()
        w.settings_button.clicked()
        self.assertFalse(w.pause_others_check.get_active())

    def test_save_with_cleared_check_passes_pause_others_false(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.assertTrue(w.pause_others_check.get_active())
        w.pause_others_check.set_active(False)
        w.save_button.clicked()
        expected = Prefs(tail=7, pause_others=False)
        self.assertEqual(("save", expected), self.prefs.calls[-1])
        self.assertEqual([("apply_prefs", expected)], self.player.calls)

    def test_autoplay_click_keeps_pause_others_from_file(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, pause_others=False)
        w.autoplay_button.clicked()
        expected = Prefs(tail=7, autoplay=False, pause_others=False)
        self.assertEqual([("load",), ("save", expected)], self.prefs.calls)
        self.assertEqual([("apply_prefs", expected)], self.player.calls)

    def test_gap_spin_range_in_ms(self) -> None:
        spin = self.window.gap_spin
        self.assertEqual((0.0, 10000.0), tuple(spin.get_range()))
        self.assertEqual(100.0, spin.get_increments()[0])
        self.assertEqual(0, spin.get_digits())

    def test_gap_spin_below_pause_others_check_and_reloaded_on_each_open(self) -> None:
        w = self.window
        grid = w.pause_others_check.get_parent()
        self.assertIs(grid, w.gap_spin.get_parent())
        check_top = grid.child_get_property(w.pause_others_check, "top-attach")
        self.assertEqual(check_top + 1, grid.child_get_property(w.gap_spin, "top-attach"))
        self.prefs.loaded = Prefs(tail=7, gap_ms=1500)
        w.settings_button.clicked()
        self.assertEqual(1500, w.gap_spin.get_value_as_int())
        w.gap_spin.set_value(4000)
        w.back_button.clicked()
        w.settings_button.clicked()
        self.assertEqual(1500, w.gap_spin.get_value_as_int())

    def test_save_takes_typed_gap_ms_without_focus_loss(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.gap_spin.set_text("2500")
        w.save_button.clicked()
        expected = Prefs(tail=7, gap_ms=2500)
        self.assertEqual(("save", expected), self.prefs.calls[-1])
        self.assertEqual([("apply_prefs", expected)], self.player.calls)

    def test_autoplay_click_keeps_gap_ms_from_file(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, gap_ms=1500)
        w.autoplay_button.clicked()
        self.assertEqual(("save", Prefs(tail=7, autoplay=False, gap_ms=1500)), self.prefs.calls[-1])

    def test_voices_error_shows_reason_and_keeps_voice_of_settings(self) -> None:
        w = self.window
        self.tts.error = TtsError("нет связи с сервисом")
        self.open_settings()
        self.assertEqual("settings", w.stack.get_visible_child_name())
        self.assertEqual(("supertonic-3", ["supertonic-3"]),
                         (w.voice_combo.get_active_id(),
                          [row[0] for row in w.voice_combo.get_model()]))
        self.assertTrue(w.settings_status.get_visible())
        self.assertEqual("Голоса TTS сервиса не получены: нет связи с сервисом",
                         w.settings_status.get_text())
        self.assertEqual({"error"}, css_classes(w.settings_status))
        w.save_button.clicked()
        self.assertEqual(("supertonic-3", 1.7), self.saved_voice())

    def test_missing_voice_of_settings_shows_first_available_and_says_so(self) -> None:
        """Голоса настроек нет в сервисе: выбран первый доступный — им и звучит синтез
        (pick_voice), — строка об этом; «Сохранить» записывает его."""
        w = self.window
        self.prefs.loaded = Prefs(tail=7, voice="удалённый")
        self.open_settings()
        self.assertEqual("aria", w.voice_combo.get_active_id())
        self.assertEqual("Голоса «удалённый» нет в TTS сервисе — звучит «aria»",
                         w.settings_status.get_text())
        w.save_button.clicked()
        self.assertEqual("aria", self.saved_voice()[0])

    def test_reopen_before_answer_shows_no_old_reason(self) -> None:
        w = self.window
        self.tts.error = TtsError("сбой")
        self.open_settings()
        w.back_button.clicked()
        self.tts.error = None
        w.settings_button.clicked()
        self.assertFalse(w.settings_status.get_visible())
        self.assertEqual("", w.settings_status.get_text())
        self.assertEqual(set(), css_classes(w.settings_status))

    def test_save_writes_prefs_then_voice_and_stays_with_success(self) -> None:
        w = self.window
        self.player.change(state("stopped", None, []))
        self.prefs.loaded = Prefs(tail=7, speaker=5, lang="en", tts_url="http://h:1")
        self.open_settings()
        w.voice_combo.set_active_id("aria")
        w.speed_spin.set_value(2.3)
        w.tail_spin.set_value(4)
        w.save_button.clicked()
        # говорящий, язык и адрес сервиса — из файла
        expected = Prefs(tail=4, voice="aria", speed=2.3, speaker=5, lang="en",
                         tts_url="http://h:1")
        self.assertEqual(("save", expected), self.prefs.calls[-1])
        self.assertEqual([("apply_prefs", expected)], self.player.calls)
        self.assertEqual("settings", w.stack.get_visible_child_name())
        self.assertTrue(w.settings_status.get_visible())
        self.assertEqual("Настройки сохранены", w.settings_status.get_text())
        self.assertEqual({"success"}, css_classes(w.settings_status))

    def listed_servers(self) -> list[str]:
        """Адреса в списке серверов экрана настроек, сверху вниз."""
        return [row.get_child().get_children()[0].get_text()
                for row in self.window.servers_box.get_children()]

    def remove_server(self, index: int) -> None:
        row = self.window.servers_box.get_children()[index]
        row.get_child().get_children()[1].clicked()

    def add_server(self, address: str) -> None:
        self.window.server_entry.set_text(address)
        self.window.server_add_button.clicked()

    def test_no_api_fields_on_settings_screen(self) -> None:
        w = self.window
        self.assertFalse(hasattr(w, "listen_host_entry") or hasattr(w, "listen_port_spin"))

    def test_servers_listed_on_open_and_reloaded_on_each_open(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, servers=("http://a:1", "http://b:2"))
        w.settings_button.clicked()
        self.assertEqual(["http://a:1", "http://b:2"], self.listed_servers())
        self.add_server("http://c:3")  # не сохранено: следующий вход читает файл заново
        w.back_button.clicked()
        w.settings_button.clicked()
        self.assertEqual(["http://a:1", "http://b:2"], self.listed_servers())

    def test_added_server_is_listed_and_saved_with_apply(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.add_server(" http://10.0.0.5:8737 ")
        self.assertEqual(["http://127.0.0.1:8737", "http://10.0.0.5:8737"], self.listed_servers())
        self.assertEqual("", w.server_entry.get_text())
        self.assertEqual([], self.player.calls)  # до «Сохранить» плеер не трогается
        w.save_button.clicked()
        expected = Prefs(tail=7, servers=("http://127.0.0.1:8737", "http://10.0.0.5:8737"))
        self.assertEqual(("save", expected), self.prefs.calls[-1])
        self.assertEqual([("apply_prefs", expected)], self.player.calls)

    def test_enter_in_address_field_adds_server(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.server_entry.set_text("http://h:9")
        w.server_entry.activate()
        self.assertEqual(["http://127.0.0.1:8737", "http://h:9"], self.listed_servers())

    def test_bad_address_shows_error_and_changes_nothing(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.add_server("example.com")
        self.assertEqual(["http://127.0.0.1:8737"], self.listed_servers())
        self.assertEqual("адрес сервера: нужен http://хост:порт без пути, а не 'example.com'",
                         w.settings_status.get_text())
        self.assertEqual({"error"}, css_classes(w.settings_status))
        self.assertEqual("example.com", w.server_entry.get_text())

    def test_server_already_listed_shows_neutral_line_and_changes_nothing(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.add_server("http://127.0.0.1:8737")
        self.assertEqual(["http://127.0.0.1:8737"], self.listed_servers())
        self.assertEqual(("http://127.0.0.1:8737 уже в списке", set()),
                         (w.settings_status.get_text(), css_classes(w.settings_status)))

    def test_any_server_can_be_removed_and_save_applies_the_rest(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, servers=("http://a:1", "http://b:2", "http://c:3"))
        w.settings_button.clicked()
        self.remove_server(1)
        self.assertEqual(["http://a:1", "http://c:3"], self.listed_servers())
        w.save_button.clicked()
        expected = Prefs(tail=7, servers=("http://a:1", "http://c:3"))
        self.assertEqual([("apply_prefs", expected)], self.player.calls)

    def test_last_server_can_be_removed(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.remove_server(0)
        self.assertEqual([], self.listed_servers())
        w.save_button.clicked()
        self.assertEqual(Prefs(tail=7, servers=()), self.player.calls[-1][1])

    def test_save_error_keeps_servers_in_list(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.add_server("http://h:9")
        self.prefs.save_error = SettingsError("не записать")
        w.save_button.clicked()
        self.assertEqual(["http://127.0.0.1:8737", "http://h:9"], self.listed_servers())
        self.assertEqual({"error"}, css_classes(w.settings_status))

    def test_cache_spins_loaded_on_open_and_saved(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, text_cache_count=11, text_cache_days=12,
                                  audio_cache_count=13, audio_cache_days=14)
        w.settings_button.clicked()
        self.assertEqual((11, 12, 13, 14),
                         (w.text_count_spin.get_value_as_int(), w.text_days_spin.get_value_as_int(),
                          w.audio_count_spin.get_value_as_int(), w.audio_days_spin.get_value_as_int()))
        w.text_count_spin.set_value(21)
        w.text_days_spin.set_value(22)
        w.audio_count_spin.set_value(23)
        w.audio_days_spin.set_value(24)
        w.save_button.clicked()
        expected = Prefs(tail=7, text_cache_count=21, text_cache_days=22,
                         audio_cache_count=23, audio_cache_days=24)
        self.assertEqual(("save", expected), self.prefs.calls[-1])
        self.assertEqual([("apply_prefs", expected)], self.player.calls)

    def test_cache_spins_start_at_one_and_take_typed_text(self) -> None:
        w = self.window
        for spin in (w.text_count_spin, w.text_days_spin, w.audio_count_spin, w.audio_days_spin):
            self.assertEqual(1.0, spin.get_range()[0])
            self.assertEqual(0, spin.get_digits())
        w.settings_button.clicked()
        w.audio_days_spin.set_text("30")
        w.save_button.clicked()
        self.assertEqual(30, self.prefs.calls[-1][1].audio_cache_days)

    def test_settings_with_servers_and_cache_fit_420(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7, servers=("http://очень-длинное-имя-хоста-" * 6 + ":8737",
                                                    "http://b:2"))
        self.open_settings()
        w.show_all()
        flush()
        minimum, _natural = w.get_preferred_width()
        self.assertLessEqual(minimum, 420)

    def test_window_shrinks_in_height_on_any_screen(self) -> None:
        """Экран настроек выше окна по умолчанию: поля прокручиваются, окно не упирается в его высоту."""
        w = self.window
        self.prefs.loaded = Prefs(tail=7, servers=("http://a:1", "http://b:2", "http://c:3"))
        self.open_settings()
        w.show_all()
        flush()
        for screen in ("settings", "main", "text"):
            w.stack.set_visible_child_name(screen)
            flush()
            minimum, _natural = w.get_preferred_height()
            self.assertLessEqual(minimum, 300, screen)

    def test_settings_screen_fields_are_voice_speed_tail_pause_others_gap(self) -> None:
        labels = []

        def collect(widget) -> None:
            if isinstance(widget, Gtk.Label):
                labels.append(widget.get_text())
            if isinstance(widget, Gtk.Container):
                widget.forall(collect)

        collect(self.window.stack.get_child_by_name("settings"))
        self.assertEqual({"Настройки", "Голос", "Говорящий", "Язык", "Скорость", "Хвост очереди",
                          "Ставить другие плееры на паузу",
                          "Пауза до и после речи, мс", "Серверы",
                          "Текст, сообщений", "Текст, дней", "Озвучка, сообщений", "Озвучка, дней",
                          "Добавить", "Сохранить", "Голоса в каталоге"},
                         {text for text in labels if text})

    def wait_ms(self, ms: int) -> None:
        loop = GLib.MainLoop()
        GLib.timeout_add(ms, loop.quit)
        loop.run()

    def test_saved_status_hides_itself(self) -> None:
        w = self.window
        w.SAVED_HIDE_MS = 50
        w.settings_button.clicked()
        w.save_button.clicked()
        self.assertTrue(w.settings_status.get_visible())
        self.wait_ms(150)
        self.assertFalse(w.settings_status.get_visible())
        self.assertEqual("", w.settings_status.get_text())
        self.assertEqual(set(), css_classes(w.settings_status))

    def test_error_after_saved_is_not_hidden_by_saved_timer(self) -> None:
        w = self.window
        w.SAVED_HIDE_MS = 50
        w.settings_button.clicked()
        w.save_button.clicked()
        w._show_status("не удалось записать", "error")
        self.wait_ms(150)
        self.assertTrue(w.settings_status.get_visible())
        self.assertEqual({"error"}, css_classes(w.settings_status))

    def test_settings_status_is_full_width_bar_at_bottom(self) -> None:
        w = self.window
        screen = w.stack.get_child_by_name("settings")
        self.assertIs(screen, w.settings_status.get_parent())
        self.assertEqual(Gtk.PackType.END,
                         screen.child_get_property(w.settings_status, "pack-type"))
        # отступ у формы, а не у экрана и стека: полоса доходит до краёв окна
        self.assertEqual(0, w.stack.get_margin_start())
        self.assertEqual(0, screen.get_margin_start())
        self.assertEqual(0, screen.get_margin_bottom())
        self.assertTrue(w.settings_status.get_style_context().has_class("bar"))

    def test_save_takes_typed_tail_without_focus_loss(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.tail_spin.set_text("12")
        w.save_button.clicked()
        self.assertEqual(12, self.prefs.calls[-1][1].tail)

    def test_save_keeps_loaded_tail_when_untouched(self) -> None:
        w = self.window
        self.prefs.loaded = Prefs(tail=7)
        w.settings_button.clicked()
        w.save_button.clicked()
        self.assertEqual(Prefs(tail=7), self.prefs.calls[-1][1])

    def test_prefs_save_error_shows_reason(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.prefs.save_error = SettingsError("settings.json не записан")
        w.save_button.clicked()
        self.assertEqual("settings.json не записан", w.settings_status.get_text())
        self.assertEqual({"error"}, css_classes(w.settings_status))
        self.assertEqual([], self.player.calls)

    def test_reopen_hides_result(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.save_button.clicked()
        self.assertEqual({"success"}, css_classes(w.settings_status))
        w.back_button.clicked()
        w.settings_button.clicked()
        self.assertFalse(w.settings_status.get_visible())
        self.assertEqual(set(), css_classes(w.settings_status))

    def test_status_hidden_after_show_all(self) -> None:
        w = self.window
        w.settings_button.clicked()
        w.show_all()
        flush()
        self.assertFalse(w.settings_status.get_visible())

    def test_back_returns_without_save(self) -> None:
        w = self.window
        w.settings_button.clicked()
        self.tts.answer()
        w.voice_combo.set_active_id("aria")
        w.back_button.clicked()
        self.assertEqual("main", w.stack.get_visible_child_name())
        self.assertEqual([], [call for call in self.prefs.calls if call[0] == "save"])


class TextScreenTest(unittest.TestCase):
    """Экран «Озвучка текста» (контракт (10)) поверх FakeTextSpeaker."""

    def setUp(self) -> None:
        self.player = FakePlayer(state("paused", None, []))
        self.text = FakeTextSpeaker()
        self.window = PlayerWindow(self.player, FakePrefs(Prefs(tail=7)), self.text,
                                   fake_tts(self))
        self.addCleanup(self.window.destroy)

    def calls(self, name: str) -> list[tuple]:
        return [call for call in self.text.calls if call[0] == name]

    def test_text_button_icon_tooltip_after_clear(self) -> None:
        w = self.window
        button = w.text_button
        self.assertFalse(button.get_label())
        self.assertEqual("text-x-generic-symbolic", icon_name(button))
        self.assertEqual("Озвучить свой текст", button.get_tooltip_text())
        row = w.settings_button.get_parent()
        self.assertEqual([w.settings_button, button], row.get_children())
        self.assertEqual(Gtk.PackType.END, row.child_get_property(button, "pack-type"))

    def test_click_opens_text_screen(self) -> None:
        w = self.window
        w.text_button.clicked()
        self.assertEqual("text", w.stack.get_visible_child_name())
        self.assertIs(w.stack.get_child_by_name("text"), w.stack.get_visible_child())
        header = w.text_back_button.get_parent()
        titles = [c.get_text() for c in header.get_children() if isinstance(c, Gtk.Label)]
        self.assertEqual(["Озвучка текста"], titles)

    def test_text_screen_order_top_to_bottom(self) -> None:
        w = self.window
        screen = w.stack.get_child_by_name("text")
        header = w.text_back_button.get_parent()
        scrolled = w.text_view.get_parent()
        self.assertIsInstance(scrolled, Gtk.ScrolledWindow)
        transport = w.text_play_button.get_parent()
        self.assertIs(transport, w.text_position.get_parent())
        self.assertEqual([header, scrolled, w.text_scale, w.text_error, transport],
                         screen.get_children())
        self.assertTrue(screen.child_get_property(scrolled, "expand"))
        self.assertEqual("go-previous-symbolic", icon_name(w.text_back_button))
        self.assertEqual(Gtk.WrapMode.WORD_CHAR, w.text_view.get_wrap_mode())
        # время слева, play справа — как в ряду главного экрана
        self.assertEqual(Gtk.PackType.START,
                         transport.child_get_property(w.text_position, "pack-type"))
        self.assertEqual(Gtk.PackType.END,
                         transport.child_get_property(w.text_play_button, "pack-type"))

    def test_text_field_has_padding_inside_frame(self) -> None:
        view = self.window.text_view
        padding = (view.get_left_margin(), view.get_right_margin(),
                   view.get_top_margin(), view.get_bottom_margin())
        self.assertEqual((TEXT_PADDING,) * 4, padding)

    def test_wide_text_does_not_hold_window_width(self) -> None:
        """Перенос строк подстраивает ширину текста под поле: поле не требует от окна ширины,
        которую однажды получило, — окно с широким текстом сужается."""
        w = self.window
        w.show_all()
        w.text_button.clicked()
        w.text_view.get_buffer().set_text("слово " * 400)
        w.resize(1500, 400)
        flush()
        scrolled = w.text_view.get_parent()
        minimum, _natural = scrolled.get_preferred_width()
        self.assertLess(minimum, 100)

    def test_typing_sets_text_from_buffer(self) -> None:
        buffer = self.window.text_view.get_buffer()
        buffer.set_text("Привет. Мир.")
        self.assertEqual(("set_text", "Привет. Мир."), self.calls("set_text")[-1])
        buffer.set_text("")
        self.assertEqual(("set_text", ""), self.calls("set_text")[-1])

    def test_clear_button_in_header_right(self) -> None:
        w = self.window
        header = w.text_back_button.get_parent()
        self.assertIs(header, w.text_clear_button.get_parent())
        self.assertEqual(Gtk.PackType.END, header.child_get_property(w.text_clear_button, "pack-type"))
        self.assertEqual("user-trash-symbolic", icon_name(w.text_clear_button))
        self.assertEqual("Очистить", w.text_clear_button.get_tooltip_text())

    def test_clear_empties_field_and_disabled_when_empty(self) -> None:
        w = self.window
        self.assertFalse(w.text_clear_button.get_sensitive())
        buffer = w.text_view.get_buffer()
        buffer.set_text("Привет.")
        self.text.change(text_state("playing", 1.0, 3.0))
        self.assertTrue(w.text_clear_button.get_sensitive())
        w.text_clear_button.clicked()
        start, end = buffer.get_bounds()
        self.assertEqual("", buffer.get_text(start, end, False))
        self.assertEqual(("set_text", ""), self.calls("set_text")[-1])
        self.text.change(text_state("empty"))
        self.assertFalse(w.text_clear_button.get_sensitive())

    def test_play_button_toggles_and_disabled_when_empty(self) -> None:
        w = self.window
        self.assertFalse(w.text_play_button.get_sensitive())
        self.text.change(text_state("stopped"))
        self.assertTrue(w.text_play_button.get_sensitive())
        w.text_play_button.clicked()
        self.assertEqual([("toggle_play_pause",)], self.text.calls)
        self.assertEqual([], self.player.calls)

    def test_play_label_and_slider_follow_state(self) -> None:
        w = self.window
        cases = (
            (text_state("synthesizing"), "⏸", True, False),
            (text_state("playing", 2.0, 5.0), "⏸", True, True),
            (text_state("paused", 3.0, 5.0), "⏵", True, True),
            (text_state("stopped", 0.0, 5.0), "⏵", True, True),
            (text_state("error", 0.0, 0.0, "процесс синтеза завершился"), "⏵", True, False),
            (text_state("empty"), "⏵", False, False),
        )
        for snapshot, label, enabled, slider in cases:
            self.text.change(snapshot)
            self.assertEqual(label, w.text_play_button.get_label(), snapshot.status)
            self.assertEqual(enabled, w.text_play_button.get_sensitive(), snapshot.status)
            self.assertEqual(slider, w.text_scale.get_sensitive(), snapshot.status)
            self.assertEqual(snapshot.position_s, w.text_scale.get_value(), snapshot.status)
            adjustment = w.text_scale.get_adjustment()
            upper = snapshot.length_s if snapshot.length_s > 0 else EMPTY_RANGE_S
            self.assertEqual(upper, adjustment.get_upper(), snapshot.status)
        self.text.change(text_state("playing", 65.0, 125.0))
        self.assertEqual("1:05 / 2:05", w.text_position.get_text())
        self.assertEqual([], self.calls("seek"), "обновление из состояния не перематывает")

    def test_error_text_under_slider_while_error_set(self) -> None:
        w = self.window
        w.show_all()
        flush()
        self.assertFalse(w.text_error.get_visible())
        self.text.change(text_state("error", error="процесс синтеза остановлен сигналом 9"))
        self.assertTrue(w.text_error.get_visible())
        self.assertEqual("процесс синтеза остановлен сигналом 9", w.text_error.get_text())
        # готовое доигрывает после сбоя синтеза: статус playing, ошибка уже есть
        self.text.change(text_state("playing", 1.0, 3.0, "синтез: нет голоса"))
        self.assertTrue(w.text_error.get_visible())
        self.assertEqual("синтез: нет голоса", w.text_error.get_text())
        self.text.change(text_state("stopped", 0.0, 3.0))
        self.assertFalse(w.text_error.get_visible())

    def test_user_slider_change_seeks_text(self) -> None:
        w = self.window
        self.text.change(text_state("paused", 0.0, 10.0))
        w.text_scale.emit("change-value", Gtk.ScrollType.JUMP, 4.0)
        self.assertEqual([("seek", 4.0)], self.calls("seek"))
        self.assertEqual([], self.player.calls)

    def test_text_drag_seeks_once_on_release(self) -> None:
        w = self.window
        self.text.change(text_state("playing", 1.0, 10.0))
        w.text_slider.press()
        w.text_scale.emit("change-value", Gtk.ScrollType.JUMP, 4.0)
        w.text_scale.emit("change-value", Gtk.ScrollType.JUMP, 6.0)
        self.text.change(text_state("playing", 2.0, 10.0))
        self.assertEqual(6.0, w.text_scale.get_value(), "пока тянут, состояние не двигает")
        self.assertEqual([], self.calls("seek"))
        w.text_slider.release()
        self.assertEqual([("seek", 6.0)], self.calls("seek"))

    def test_text_screen_sets_main_player_aside_and_back(self) -> None:
        w = self.window
        w.text_button.clicked()
        self.assertEqual([("open_text",)], self.player.calls)
        w.text_back_button.clicked()
        self.assertEqual([("open_text",), ("close_text",)], self.player.calls)

    def test_back_pauses_playing_text(self) -> None:
        w = self.window
        w.text_button.clicked()
        self.text.change(text_state("playing", 1.0, 5.0))
        w.text_back_button.clicked()
        self.assertEqual("main", w.stack.get_visible_child_name())
        self.assertEqual([("toggle_play_pause",)], self.text.calls)
        self.assertEqual("paused", self.text.state().status)

    def test_back_pauses_synthesizing_text(self) -> None:
        w = self.window
        w.text_button.clicked()
        self.text.change(text_state("synthesizing"))
        w.text_back_button.clicked()
        self.assertEqual("main", w.stack.get_visible_child_name())
        self.assertEqual([("toggle_play_pause",)], self.text.calls)

    def test_back_leaves_silent_text_alone(self) -> None:
        w = self.window
        for status in ("empty", "paused", "stopped", "error"):
            self.text.calls.clear()
            w.text_button.clicked()
            self.text.change(text_state(status))
            w.text_back_button.clicked()
            self.assertEqual("main", w.stack.get_visible_child_name(), status)
            self.assertEqual([], self.text.calls, status)

    def test_main_play_with_silent_text_toggles_only_player(self) -> None:
        w = self.window
        self.text.change(text_state("paused", 1.0, 5.0))
        w.play_pause_button.clicked()
        self.assertEqual([], self.text.calls)
        self.assertEqual([("toggle_play_pause",)], self.player.calls)

    def test_refresh_tick_updates_text_position(self) -> None:
        """Позиция играющего своего текста сама on_change не шлёт: её двигает тик окна."""
        w = self.window
        self.text.snapshot = text_state("playing", 3.0, 10.0)
        w._refresh()
        self.assertEqual(3.0, w.text_scale.get_value())

    def test_speaking_sentence_highlighted(self) -> None:
        """Звучащее предложение подсвечено тегом; курсор и текст подсветка не трогает."""
        w = self.window
        buffer = w.text_view.get_buffer()
        buffer.set_text("Раз два. Три.")
        buffer.place_cursor(buffer.get_start_iter())
        calls = len(self.text.calls)

        def highlighted() -> str:
            return "".join(ch for i, ch in enumerate("Раз два. Три.")
                           if buffer.get_iter_at_offset(i).has_tag(w._speaking_tag))

        def cursor() -> int:
            return buffer.get_iter_at_mark(buffer.get_insert()).get_offset()

        self.text.change(TextState("playing", 0.5, 2.0, "", (0, 8)))
        self.assertEqual("Раз два.", highlighted())
        self.text.change(TextState("playing", 1.0, 2.0, "", (9, 13)))
        self.assertEqual("Три.", highlighted())
        self.assertEqual(0, cursor())
        self.text.change(text_state("stopped"))
        self.assertEqual("", highlighted())
        self.assertEqual(calls, len(self.text.calls))  # подсветка текст не меняет


class FakeMediaKeys:
    """Контракт MediaKeys для окна: hold() записывает, нужен ли захват; on_key ставит окно."""

    def __init__(self) -> None:
        self.held = False
        self.on_key = lambda _key: None

    def hold(self, wanted: bool) -> None:
        self.held = wanted


def space(state: Gdk.ModifierType = Gdk.ModifierType(0)) -> Gdk.EventKey:
    event = Gdk.Event.new(Gdk.EventType.KEY_PRESS).key
    event.keyval = Gdk.KEY_space
    event.state = state
    return event


class HotkeysTest(unittest.TestCase):
    """Пробел и медиакнопки — play/pause видимого экрана; захват кнопок — пока озвучка идёт."""

    def setUp(self) -> None:
        self.player = FakePlayer(state("idle", None, []))
        self.text = FakeTextSpeaker()
        self.keys = FakeMediaKeys()
        self.window = PlayerWindow(self.player, FakePrefs(Prefs(tail=7)), self.text,
                                   fake_tts(self), media_keys=self.keys)
        self.addCleanup(self.window.destroy)

    def press(self, event: Gdk.EventKey | None = None) -> bool:
        return self.window._on_key_press(self.window, event or space())

    def test_space_toggles_main(self) -> None:
        self.window.play_pause_button.grab_focus()
        self.assertTrue(self.press())
        self.assertEqual([("toggle_play_pause",)], self.player.calls)

    def test_space_with_modifier_or_on_settings_ignored(self) -> None:
        self.assertFalse(self.press(space(Gdk.ModifierType.CONTROL_MASK)))
        self.window.settings_button.clicked()
        self.assertFalse(self.press())
        self.assertEqual([], self.player.calls)

    def test_space_in_text_field_types(self) -> None:
        w = self.window
        w.text_button.clicked()
        self.assertFalse(self.press())  # фокус в поле: пробел печатается
        self.text.change(text_state("stopped"))  # кнопка активна и берёт фокус
        w.text_play_button.grab_focus()
        self.assertTrue(self.press())
        self.assertEqual([("toggle_play_pause",)], self.text.calls)

    def test_play_key_toggles_pause_key_only_pauses(self) -> None:
        self.keys.on_key("Play")
        self.assertEqual([("toggle_play_pause",)], self.player.calls)
        self.keys.on_key("Pause")  # idle: пауза ничего не делает
        self.player.change(state("playing", None, []))
        self.keys.on_key("Pause")
        self.keys.on_key("Next")
        self.assertEqual(2, len(self.player.calls))

    def test_keys_on_text_screen_go_to_text(self) -> None:
        self.window.text_button.clicked()
        self.text.change(text_state("playing"))
        self.keys.on_key("Pause")
        self.keys.on_key("Pause")
        self.assertEqual([("toggle_play_pause",)], self.text.calls)
        self.assertEqual([], [c for c in self.player.calls if c[0] == "toggle_play_pause"])

    def test_hold_while_sounding_or_paused(self) -> None:
        """Пауза — для всего: кнопки у плеера и на паузе, следующее нажатие продолжает озвучку."""
        self.assertFalse(self.keys.held)
        self.player.change(state("playing", None, []))
        self.assertTrue(self.keys.held)
        self.player.change(state("paused", None, []))
        self.assertTrue(self.keys.held)
        self.player.change(state("stopped", None, []))
        self.assertFalse(self.keys.held)
        self.text.change(text_state("synthesizing"))
        self.assertTrue(self.keys.held)
        self.text.change(text_state("paused"))
        self.assertTrue(self.keys.held)
        self.text.change(text_state("stopped"))
        self.assertFalse(self.keys.held)


class TrayMenuTest(unittest.TestCase):
    def test_quit_item_calls_quit(self) -> None:
        calls = []
        menu = tray_menu(lambda: calls.append("quit"))
        self.addCleanup(menu.destroy)
        items = {item.get_label(): item for item in menu.get_children()}
        self.assertEqual(["Выход"], list(items))
        items["Выход"].activate()
        self.assertEqual(["quit"], calls)


class TrayClickTest(unittest.TestCase):
    def setUp(self) -> None:
        self.window = Gtk.Window()
        self.addCleanup(self.window.destroy)

    def test_left_click_shows_hidden_window(self) -> None:
        tray_click(self.window, Gdk.BUTTON_PRIMARY, Gdk.CURRENT_TIME)
        self.assertTrue(self.window.get_visible())

    def test_left_click_keeps_open_window_open(self) -> None:
        self.window.show()
        tray_click(self.window, Gdk.BUTTON_PRIMARY, Gdk.CURRENT_TIME)
        self.assertTrue(self.window.get_visible())

    def test_other_button_does_nothing(self) -> None:
        tray_click(self.window, Gdk.BUTTON_SECONDARY, Gdk.CURRENT_TIME)
        self.assertFalse(self.window.get_visible())


class MissingMechanismsTest(unittest.TestCase):
    """Без MPRIS (macOS) его поля скрыты, а значения из файла «Сохранить» не теряет."""

    def setUp(self) -> None:
        self.player = FakePlayer(state("idle", None, [], 0.0))
        self.prefs = FakePrefs(Prefs(tail=7, pause_others=False, gap_ms=1500))
        self.window = PlayerWindow(self.player, self.prefs, FakeTextSpeaker(), fake_tts(self),
                                   pause_others_available=False)
        self.addCleanup(self.window.destroy)

    def test_fields_are_hidden_and_values_survive_save(self) -> None:
        w = self.window
        for widget in (w.pause_others_check, w.gap_spin):
            self.assertIsNone(widget.get_parent())
        w.settings_button.clicked()
        w.save_button.clicked()
        self.assertEqual(("save", Prefs(tail=7, pause_others=False, gap_ms=1500)),
                         self.prefs.calls[-1])


class TrayFallbackTest(unittest.TestCase):
    """Без XApp — Gtk.StatusIcon: левый клик поднимает окно."""

    def test_status_icon_activates_window(self) -> None:
        window = Gtk.Window()
        self.addCleanup(window.destroy)
        with mock.patch.object(window_module, "XApp", None):
            tray = TrayIcon(window, lambda: None)
        self.assertIsInstance(tray._icon, Gtk.StatusIcon)
        tray._icon.emit("activate")
        self.assertTrue(window.get_visible())


if __name__ == "__main__":
    unittest.main()
