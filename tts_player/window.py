"""Окно плеера и значок в трее. Что показывать — решает tts_player.view над player.state();
команды уходят в Player только через его методы."""
import logging
import math
import threading
from dataclasses import replace
from typing import Callable

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

try:  # значок XApp — в Cinnamon, MATE, Xfce; без библиотеки (macOS) — Gtk.StatusIcon
    gi.require_version("XApp", "1.0")
    from gi.repository import XApp  # noqa: E402
except (ValueError, ImportError):
    XApp = None

from tts_player.media_keys import MediaKeys  # noqa: E402
from tts_player.model import Message, SpeechVoice  # noqa: E402
from tts_player.player import PlayerState  # noqa: E402
from tts_player.player_settings import PlayerSettings  # noqa: E402
from tts_player.settings_error import SettingsError  # noqa: E402
from tts_player.synthesizer import pick_voice  # noqa: E402
from tts_player.text_speaker import (MARKED_STATUSES, SOUNDING_STATUSES,  # noqa: E402
                                     TextSpeaker, TextState)
from tts_player.tts_client import CatalogVoice, TtsClient, TtsError, Voice  # noqa: E402
from tts_player.view import (CatalogRow, MessageRow, ServerListed, SessionRow, catalog_rows,  # noqa: E402
                             dragged_rows, drop_gap, gap_row, play_pause_enabled,
                             play_pause_label, position_label, stop_enabled, text_play_enabled,
                             text_play_pause_label, text_position_label, tree_rows, with_server,
                             TrackWindow, TrackBar, track_bar, DOT_CURRENT, DOT_HIDDEN)

log = logging.getLogger(__name__)

APP_ICON = "audio-x-generic"  # один значок у трея и окна: панель задач берёт значок окна
FOLDER_OPEN_ARROW = "▾"
FOLDER_CLOSED_ARROW = "▸"
FOLDER_OPEN_ICON = "folder-open-symbolic"
FOLDER_CLOSED_ICON = "folder-symbolic"
# ссылка «[ удалить ]» в строке сессии — текст, а не кнопка: строка не выше строки дорожки;
# сессия убирается из списка только после «Удалить» в окне подтверждения
SESSION_LINK = "session-link"  # имя виджета ссылки: тесты отличают её от заголовка
REMOVE_SESSION_LINK = "[\u00a0удалить\u00a0]"
REMOVE_SESSION_TIP = "Удалить сессию"
REMOVE_SESSION_QUESTION = "Удалить сессию «{title}»?"
REMOVE_SESSION_DETAIL = "Сообщения сессии и их звук будут удалены."
REMOVE_SESSION_CANCEL = "Отмена"
REMOVE_SESSION_ACCEPT = "Удалить"
# колонка справа от списка, как полоса прокрутки: ▲, точки сообщений, ▼ (view.TrackBar)
TRACK_UP = "track-up"  # имена виджетов стрелок
TRACK_DOWN = "track-down"
DOT_STEP = 14  # шаг точек, px; не помещаются — сжимаются
DOT_RADIUS = 3.0
DOT_WIDTH = 16  # ширина колонки точек
DOT_HIDDEN_ALPHA = 0.3  # точка за окном дорожек — бледная
TRACK_UP_LINK = "▲"
TRACK_DOWN_LINK = "▼"
TRACK_UP_TIP = "Сообщение раньше"
TRACK_DOWN_TIP = "Сообщение позже"
TEXT_SCREEN_TITLE = "Озвучка текста"  # заголовок экрана "text"
SAVED_TEXT = "Настройки сохранены"
VOICE_MISSING_TEXT = "Голоса «{chosen}» нет в TTS сервисе — звучит «{voice}»"
VOICE_REMOVED_USING_TEXT = "Голос «{chosen}» удалён — звучит «{voice}»"
VOICES_FAILED_TEXT = "Голоса TTS сервиса не получены: {error}"
CATALOG_TITLE = "Голоса в каталоге"
CATALOG_FAILED_TEXT = "Каталог голосов не получен: {error}"
CATALOG_ROW_TEXT = "{id} · {size}"
DOWNLOADING_ACTION = "Скачивается…"
REMOVING_ACTION = "Удаляется…"
VOICE_DOWNLOADED_TEXT = "Голос «{id}» скачан"
VOICE_REMOVED_TEXT = "Голос «{id}» удалён"
DOWNLOAD_FAILED_TEXT = "Голос «{id}» не скачан: {error}"
REMOVE_FAILED_TEXT = "Голос «{id}» не удалён: {error}"
REMOVE_VOICE_QUESTION = "Удалить голос «{id}»?"
REMOVE_VOICE_DETAIL = "Голос будет удалён из TTS сервиса; скачать его можно будет заново."
STATUS_SUCCESS = "success"
STATUS_ERROR = "error"
STATUS_NOTE = "note"  # пояснение без успеха и без ошибки
STATUS_BAR = "bar"  # полоса во всю ширину окна у нижнего края
SCREEN_MARGIN = 12
TEXT_PADDING = 8  # текст в поле «Озвучка текста» не прижат к рамке
# блок результата на экране настроек: провайдер ставится только на этот Label
# медиакнопки захвачены, пока главный плеер в одном из этих статусов или свой текст — в
# SOUNDING_STATUSES или MARKED_STATUSES: пауза — для всего, музыка на ней молчит (Player), и
# следующее нажатие продолжает озвучку
MAIN_HOLD_STATUSES = ("playing", "paused")
PLAY_KEY = "Play"
PAUSE_KEY = "Pause"
# пробел с этими модификаторами — не горячая клавиша
SPACE_MODIFIERS = (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
                   | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.SUPER_MASK)
SPEAKING_TAG = "speaking"
# доля высоты поля сверху и снизу, куда прокрутка не ставит начало звучащего предложения
SPEAKING_MARGIN = 0.2
SPEAKING_ALPHA = 0.3
STATUS_CSS = b"""
label.success, label.error, label.note { padding: 6px 8px; border-radius: 4px; }
label.success { background-color: alpha(#2e7d32, 0.25); border: 1px solid alpha(#2e7d32, 0.4); }
label.note { background-color: alpha(#808080, 0.25); border: 1px solid alpha(#808080, 0.4); }
label.error { color: #ffffff; background-color: #c62828; border: 1px solid #8e0000; }
label.bar { padding: 3px 12px; border-radius: 0; border-width: 1px 0 0 0; }
"""


# промежуток, куда встанет перетаскиваемая папка: полоса цвета выделения, раздвигает строки
DROP_ABOVE = "drop-above"
DROP_BELOW = "drop-below"
DROP_CSS = b"""
row.drop-above { border-top: 3px solid @theme_selected_bg_color; }
row.drop-below { border-bottom: 3px solid @theme_selected_bg_color; }
"""
EMPTY_RANGE_S = 1.0  # диапазон ползунка без длины: бегунок виден в начале полосы


class SeekSlider:
    """Ползунок позиции с перемоткой: сдвиг пользователем — seek(значение); при перетаскивании —
    один seek по отпусканию и только если двигали. Пока тянут, show() ползунок не двигает.
    Один на главном экране (Player.seek) и один на экране «Озвучка текста» (TextSpeaker.seek)."""

    def __init__(self, seek: Callable[[float], None]) -> None:
        self._seek = seek
        self._dragging = False
        self._drag_value: float | None = None  # change-value за перетаскивание; None — не двигали
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 1.0)
        self.scale.set_draw_value(False)
        self.scale.connect("button-press-event", lambda _scale, _event: self.press())
        self.scale.connect("button-release-event", lambda _scale, _event: self.release())
        self.scale.connect("change-value", self._on_change)
        self.scale.connect("grab-broken-event", lambda _scale, _event: self.end_drag())

    def show(self, position_s: float, length_s: float) -> None:
        """Позиция из состояния; set_range/set_value не шлют change-value — перемотки нет.
        Длины нет — диапазон EMPTY_RANGE_S: у пустого диапазона GTK не рисует ни бегунок, ни
        полосу, и ползунок пропадает."""
        if self._dragging:
            return
        self.scale.set_range(0.0, length_s if length_s > 0 else EMPTY_RANGE_S)
        self.scale.set_value(position_s)

    def press(self) -> bool:
        self._dragging = True
        self._drag_value = None
        return False

    def release(self) -> bool:
        """seek — только если ползунок двигали: щелчок на месте не перематывает."""
        value = self._drag_value
        self.end_drag()
        if value is not None:
            self._seek(value)
        return False

    def end_drag(self) -> bool:
        """Отпускание не придёт (grab-broken, окно спрятано): ползунок снова за состоянием."""
        self._dragging = False
        self._drag_value = None
        return False

    def _on_change(self, _scale, _scroll, value: float) -> bool:
        """Пользователь сдвинул ползунок; при перетаскивании seek — по отпусканию."""
        if self._dragging:
            self._drag_value = value
        else:
            self._seek(value)
        return False


class PlayerWindow(Gtk.Window):
    """Три экрана в одном Gtk.Stack.

    "main" сверху вниз: ряд служебных значков — слева «Настройки», справа «Озвучить свой
    текст»; дерево сессий — папки (открыта одна или ни одной: открытая — активная), дорожки
    открытой — под её заголовком с отступом, окном из «Хвост очереди» сообщений (TrackWindow:
    последние; справа от списка колонка, как полоса прокрутки: ▲ ▼ сдвигают окно на одно — доступны,
    когда сообщений больше хвоста, — между ними точки сообщений), справа в строке папки —
    ссылка «[ удалить ]» (после подтверждения); папку перетаскивают за заголовок вверх или вниз
    (Player.move_session); ползунок позиции; строка сбоя синтеза (PlayerState.error); ряд со
    временем слева, ⏹, play/pause и ⏩ автовоспроизведения справа (⏩ — крайняя справа):
    нажатая ⏩ открывает новые сессии и сессию, где вводят текст; отжатая — нет.
    "settings": хвост очереди, голос TTS сервиса, говорящий, язык и скорость (PlayerSettings);
    голоса — из TtsClient.voices в фоне, говорящие и языки — из выбранного голоса, голоса
    настроек нет — выбран первый доступный и строка об этом (pick_voice, им же звучит синтез);
    ниже список каталога (TtsClient.catalog) с размером и кнопкой «Скачать» или «Удалить» (после
    подтверждения), оба — в фоне; «Сохранить» пишет настройки и остаётся на экране, итог — в
    блоке внизу; стрелка назад возвращает без записи. Пауза других плееров и её тишина (pause_others_available)
    показаны, только если механизм есть: MPRIS по D-Bus. "text": свой текст (TextSpeaker) — поле ввода, ползунок, ошибка,
    время и play/pause; переход на экран — как в другую сессию: главный плеер на паузе и сам
    не начинает, пока экран открыт; стрелка назад ставит звучащий свой текст на паузу и
    возвращает прежнюю активную сессию; мусорка «Очистить» стирает поле.

    Пробел и медиакнопка Play (клавиатура, гарнитура) — play/pause видимого экрана: «text» —
    свой текст, иначе главный плеер; Pause — только пауза. Пробел не перехватывается в поле
    ввода и на экране настроек. Медиакнопки (MediaKeys) захвачены, пока озвучка звучит или
    стоит на паузе; после остановки и конца очереди они достаются другим плеерам.

    Один звук за раз: play/pause главного экрана при звучащем своём тексте сначала ставит его
    на паузу. Обновляется по on_change плеера и TextSpeaker и, пока окно видно, таймером
    REFRESH_MS — позиция играющего файла сама on_change не вызывает. Закрытие прячет окно в трей.
    """
    REFRESH_MS = 250
    # размер окна при старте, логические пиксели: тот, до которого его растягивал пользователь
    DEFAULT_WIDTH = 661
    DEFAULT_HEIGHT = 506
    SAVED_HIDE_MS = 2000  # «Настройки сохранены» гаснет само; ошибка остаётся до закрытия экрана
    TRACK_INDENT = 28  # отступ дорожки от левого края: под значком папки
    SPEED_STEP = 0.1
    CACHE_LIMIT_MAX = GLib.MAXINT  # потолок поля Gtk.SpinButton; файл допускает любое целое ≥ 1
    CACHE_DIGITS = 4  # ширина полей срока и количества: без неё спин по MAXINT растянул бы окно; до 9999 видно целиком
    SPEED_DIGITS = 2  # 1.25 из настроек не округляется спином при потере фокуса
    GAP_STEP_MS = 100
    CATALOG_MIN_HEIGHT = 120  # список каталога виден хотя бы в несколько строк

    def __init__(self, player, prefs: PlayerSettings, text_speaker: TextSpeaker,
                 tts: TtsClient, *, pause_others_available: bool = True,
                 media_keys: MediaKeys | None = None) -> None:
        super().__init__(title="TTS Player")
        self._media_keys = media_keys
        self._main_status = "idle"
        self._text_status = "empty"
        self.remove_dialog: Gtk.MessageDialog | None = None  # открытое подтверждение удаления
        self._pause_others_available = pause_others_available
        self._player = player
        self._prefs = prefs
        self._tts = tts
        # номер последнего запроса к TTS сервису по виду запроса: старые ответы не показываются
        self._requests: dict[str, int] = {}
        self._catalog: list[CatalogVoice] = []  # каталог последнего ответа
        self._changing: dict[str, str] = {}  # голос -> надпись кнопки, пока он скачивается или удаляется
        self._voices: list[Voice] = []  # голоса последнего ответа: говорящие и языки — из выбранного
        self._filling = False  # списки заполняются кодом: выбор в них — не выбор пользователя
        self._text_speaker = text_speaker
        self._refresh_id = 0
        self._status_hide_id = 0
        self._shown_rows: list[SessionRow | MessageRow] | None = None
        # сообщения последнего состояния: строки равны по тексту, а объекты Message могут быть
        # новыми, поэтому снимок обновляется на каждом состоянии, а не только при перестройке
        self._shown_messages: list[Message] = []
        self._track = TrackWindow()  # какие дорожки открытой папки видны
        self.set_default_size(self.DEFAULT_WIDTH, self.DEFAULT_HEIGHT)
        self.set_icon_name(APP_ICON)

        self.slider = SeekSlider(player.seek)
        self.scale = self.slider.scale
        self.position_label_widget = Gtk.Label(xalign=0.0)

        self.stop_button = self._button("⏹", player.stop)
        self.play_pause_button = self._button("", self._toggle_main)
        self.settings_button = self._icon_button("emblem-system-symbolic", "Настройки",
                                                 self._open_settings)
        self.text_button = self._icon_button("text-x-generic-symbolic", "Озвучить свой текст",
                                             self._open_text)

        self.autoplay_button = Gtk.ToggleButton()
        self.autoplay_button.set_image(
            Gtk.Image.new_from_icon_name("media-seek-forward-symbolic", Gtk.IconSize.BUTTON))
        self.autoplay_button.set_tooltip_text(
            "Автовоспроизведение: новые чаты и чат, где пишут, открываются и звучат сами")
        self._autoplay_handler = self.autoplay_button.connect("toggled", self._on_autoplay_toggled)

        # время слева, справа ⏹, play/pause и ⏩ автовоспроизведения (крайняя справа)
        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        buttons.pack_start(self.position_label_widget, False, False, 0)
        buttons.pack_end(self.autoplay_button, False, False, 0)
        buttons.pack_end(self.play_pause_button, False, False, 0)
        buttons.pack_end(self.stop_button, False, False, 0)

        self.tree = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.tree.set_activate_on_single_click(True)
        self.tree.connect("row-activated", self._on_row_activated)
        # папку ведут мышью с зажатой кнопкой вверх или вниз (не drag-and-drop GTK): взятая уходит
        # из списка, полоса между оставшимися папками показывает, куда она встанет
        self._pressed: tuple[str, float] | None = None  # (сессия, y нажатия) на заголовке папки
        self._dragged: str | None = None  # тащат эту папку: указатель ушёл от нажатия дальше порога
        self._dropped = False  # отпускание после перетаскивания — не щелчок по строке
        self._drop_gap: int | None = None  # промежуток под указателем
        self._visible: list[int] = []  # строки дерева без взятой папки
        self._drop_css = Gtk.CssProvider()
        self._drop_css.load_from_data(DROP_CSS)
        self.tree.add_events(Gdk.EventMask.BUTTON_MOTION_MASK)
        self.tree.connect("button-press-event", self._on_tree_press)
        self.tree.connect("motion-notify-event", self._on_tree_motion)
        self.tree.connect("button-release-event", self._on_tree_release)
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scrolled.add(self.tree)
        # справа от списка — колонка ▲ точки ▼ окна дорожек (TrackBar)
        self.shown_bar: TrackBar | None = None
        self._up_slot = Gtk.Box()
        self._down_slot = Gtk.Box()
        self.track_dots = Gtk.DrawingArea()
        self.track_dots.set_size_request(DOT_WIDTH, -1)
        self.track_dots.connect("draw", self._draw_dots)
        self.track_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.track_bar.pack_start(self._up_slot, False, False, 0)
        self.track_bar.pack_start(self.track_dots, True, True, 0)
        self.track_bar.pack_end(self._down_slot, False, False, 0)
        list_area = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        list_area.pack_start(scrolled, True, True, 0)
        list_area.pack_start(self.track_bar, False, False, 0)
        self.main_error = self._status_label()
        self.main_error.get_style_context().add_class(STATUS_ERROR)

        # ряд служебных значков наверху: «Озвучка текста» прижат к правому краю
        tools = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        tools.pack_start(self.settings_button, False, False, 0)
        tools.pack_end(self.text_button, False, False, 0)

        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=SCREEN_MARGIN)
        main.pack_start(tools, False, False, 0)
        main.pack_start(list_area, True, True, 0)
        main.pack_start(self.scale, False, False, 0)
        main.pack_start(self.main_error, False, False, 0)
        main.pack_start(buttons, False, False, 0)

        self.stack = Gtk.Stack()
        self.stack.add_named(main, "main")
        self.stack.add_named(self._settings_screen(), "settings")
        self.stack.add_named(self._text_screen(), "text")
        self.add(self.stack)
        self.stack.show_all()
        self.stack.set_visible_child_name("main")

        self.connect("delete-event", self._on_delete)
        self.connect("destroy", self._forget_requests)
        self.connect("show", self._on_show)
        self.connect("hide", self._on_hide)
        self.connect("key-press-event", self._on_key_press)
        if media_keys is not None:
            media_keys.on_key = self._on_media_key
        player.on_change = self._show_state
        text_speaker.on_change = self._show_text
        self._show_state(player.state())
        self._show_text(text_speaker.state())

    @staticmethod
    def _button(label: str, command) -> Gtk.Button:
        button = Gtk.Button(label=label)
        button.connect("clicked", lambda _button: command())
        return button

    @staticmethod
    def _icon_button(icon: str, tooltip: str, command) -> Gtk.Button:
        """Значок без текста; что делает — в подсказке."""
        button = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.BUTTON)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.set_tooltip_text(tooltip)
        button.connect("clicked", lambda _button: command())
        return button

    def _settings_screen(self) -> Gtk.Box:
        """Экран настроек: стрелка назад, голос, скорость, хвост, флажок паузы других плееров,
        пауза до и после речи, сколько хранить текста и озвучки (сообщений и дней), список
        серверов с полем «Добавить», «Сохранить», блок итога."""
        self.back_button = self._icon_button("go-previous-symbolic", "Назад", self._show_main)
        self.voice_combo = Gtk.ComboBoxText()
        self.speaker_combo = Gtk.ComboBoxText()
        self.lang_combo = Gtk.ComboBoxText()
        for combo in (self.voice_combo, self.speaker_combo, self.lang_combo):
            for renderer in combo.get_cells():
                # длинное имя голоса обрезается, а не растягивает окно
                renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
        self.voice_combo.connect("changed", self._on_voice_changed)
        self.speed_spin = Gtk.SpinButton.new_with_range(
            PlayerSettings.SPEED_MIN, PlayerSettings.SPEED_MAX, self.SPEED_STEP)
        self.speed_spin.set_digits(self.SPEED_DIGITS)
        self.tail_spin = Gtk.SpinButton.new_with_range(
            PlayerSettings.TAIL_MIN, PlayerSettings.TAIL_MAX, 1)
        self.tail_spin.set_digits(0)
        self.pause_others_check = Gtk.CheckButton(label="Ставить другие плееры на паузу")
        self.gap_spin = Gtk.SpinButton.new_with_range(
            PlayerSettings.GAP_MIN_MS, PlayerSettings.GAP_MAX_MS, self.GAP_STEP_MS)
        self.gap_spin.set_digits(0)
        self.text_count_spin = self._cache_spin()
        self.text_days_spin = self._cache_spin()
        self.audio_count_spin = self._cache_spin()
        self.audio_days_spin = self._cache_spin()
        self._servers: list[str] = []  # список экрана: в файл и в плеер — по «Сохранить»
        self.servers_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.server_entry = Gtk.Entry(placeholder_text="http://хост:порт")
        self.server_entry.set_width_chars(8)  # узкое: Gtk.Entry по умолчанию просит ~20 знаков
        self.server_entry.connect("activate", lambda _entry: self._add_server())
        self.server_add_button = self._button("Добавить", self._add_server)
        self.save_button = self._button("Сохранить", self._save_settings)
        self.settings_status = self._status_label()
        self.settings_status.get_style_context().add_class(STATUS_BAR)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.pack_start(self.back_button, False, False, 0)
        header.pack_start(Gtk.Label(label="Настройки", xalign=0.0), False, False, 0)

        fields = Gtk.Grid(row_spacing=6, column_spacing=12)
        rows: list[tuple[str, Gtk.Widget]] = [("Голос", self.voice_combo),
                                              ("Говорящий", self.speaker_combo),
                                              ("Язык", self.lang_combo),
                                              ("Скорость", self.speed_spin),
                                              ("Хвост очереди", self.tail_spin)]
        # скрытые поля не прикреплены, но значения из файла держат: «Сохранить» их не теряет
        if self._pause_others_available:
            rows += [("", self.pause_others_check),
                     ("Пауза до и после речи, мс", self.gap_spin)]
        rows += [("Текст, сообщений", self.text_count_spin),
                 ("Текст, дней", self.text_days_spin),
                 ("Озвучка, сообщений", self.audio_count_spin),
                 ("Озвучка, дней", self.audio_days_spin)]
        for row, (label, widget) in enumerate(rows):
            if label:
                fields.attach(Gtk.Label(label=label, xalign=0.0), 0, row, 1, 1)
                fields.attach(widget, 1, row, 1, 1)
            else:  # флажок — во всю ширину
                fields.attach(widget, 0, row, 2, 1)
        for combo in (self.voice_combo, self.speaker_combo, self.lang_combo):
            combo.set_hexpand(True)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        actions.pack_end(self.save_button, False, False, 0)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.pack_start(fields, False, False, 0)
        body.pack_start(self._servers_block(), False, False, 0)
        body.pack_start(self._catalog_block(), True, True, 0)
        # поля прокручиваются: экраны лежат в одном Gtk.Stack, и без прокрутки высота настроек
        # стала бы наименьшей высотой окна на любом экране
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scrolled.add(body)

        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=SCREEN_MARGIN)
        form.pack_start(header, False, False, 0)
        form.pack_start(scrolled, True, True, 0)
        form.pack_end(actions, False, False, 0)  # «Сохранить» внизу справа, над блоком итога

        # блок итога вне отступа формы: полоса во всю ширину у нижнего края окна
        screen = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        screen.pack_start(form, True, True, 0)
        screen.pack_end(self.settings_status, False, False, 0)
        return screen

    def _cache_spin(self) -> Gtk.SpinButton:
        spin = Gtk.SpinButton.new_with_range(
            PlayerSettings.CACHE_LIMIT_MIN, self.CACHE_LIMIT_MAX, 1)
        spin.set_digits(0)
        spin.set_width_chars(self.CACHE_DIGITS)
        return spin

    def _servers_block(self) -> Gtk.Box:
        """Заголовок, список адресов серверов (у каждого «убрать») и поле с кнопкой «Добавить»."""
        adding = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        adding.pack_start(self.server_entry, True, True, 0)
        adding.pack_start(self.server_add_button, False, False, 0)
        block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        block.pack_start(Gtk.Label(label="Серверы", xalign=0.0), False, False, 0)
        block.pack_start(self.servers_box, False, False, 0)
        block.pack_start(adding, False, False, 0)
        return block

    def _show_servers(self) -> None:
        """Список экрана — в строки: адрес (длинный обрезается) и значок «убрать»."""
        for row in self.servers_box.get_children():
            self.servers_box.remove(row)
        for address in self._servers:
            label = Gtk.Label(label=address, xalign=0.0, hexpand=True,
                              ellipsize=Pango.EllipsizeMode.END)
            label.set_tooltip_text(address)
            remove = self._icon_button("list-remove-symbolic", "Убрать сервер",
                                       lambda address=address: self._remove_server(address))
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            line.pack_start(label, True, True, 0)
            line.pack_start(remove, False, False, 0)
            self.servers_box.add(line)
        self.servers_box.show_all()

    def _add_server(self) -> None:
        """Адрес из поля — в список экрана; не http://хост:порт — красная строка с причиной, уже в
        списке — нейтральная строка; в обоих случаях поле остаётся как набрано."""
        try:
            self._servers = with_server(self._servers, self.server_entry.get_text())
        except ValueError as error:
            self._show_status(str(error), STATUS_ERROR)
            return
        except ServerListed as listed:
            self._show_status(str(listed), STATUS_NOTE)
            return
        self.server_entry.set_text("")
        self._show_servers()

    def _remove_server(self, address: str) -> None:
        self._servers = [server for server in self._servers if server != address]
        self._show_servers()

    def _catalog_block(self) -> Gtk.Box:
        """Заголовок и список голосов каталога: у каждого размер и кнопка «Скачать» или «Удалить»."""
        self.catalog_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      min_content_height=self.CATALOG_MIN_HEIGHT)
        scrolled.add(self.catalog_box)
        block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        block.pack_start(Gtk.Label(label=CATALOG_TITLE, xalign=0.0), False, False, 0)
        block.pack_start(scrolled, True, True, 0)
        return block

    def _show_catalog_rows(self) -> None:
        """Список каталога заново из последнего ответа; у голоса, что скачивается или удаляется,
        кнопка занята."""
        for old in self.catalog_box.get_children():
            old.destroy()
        for row in catalog_rows(self._catalog):
            self.catalog_box.add(self._catalog_row(row))
        self.catalog_box.show_all()

    def _catalog_row(self, row: CatalogRow) -> Gtk.Box:
        # длинное имя голоса обрезается, а не растягивает окно
        name = Gtk.Label(label=CATALOG_ROW_TEXT.format(id=row.id, size=row.size), xalign=0.0,
                         ellipsize=Pango.EllipsizeMode.END)
        busy = self._changing.get(row.id)
        button = self._button(busy or row.action, lambda: self._on_catalog_action(row))
        button.set_sensitive(busy is None)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, margin=4)
        box.pack_start(name, True, True, 0)
        box.pack_end(button, False, False, 0)
        return box

    def _on_catalog_action(self, row: CatalogRow) -> None:
        if row.installed:
            self._confirm_removal(REMOVE_VOICE_QUESTION.format(id=row.id), REMOVE_VOICE_DETAIL,
                                  lambda: self._change_voice(row.id, REMOVING_ACTION, self._tts.remove, True,
                                                             VOICE_REMOVED_TEXT, REMOVE_FAILED_TEXT))
        else:
            self._change_voice(row.id, DOWNLOADING_ACTION, self._tts.install, False,
                               VOICE_DOWNLOADED_TEXT, DOWNLOAD_FAILED_TEXT)

    def _change_voice(self, voice_id: str, busy_label: str, command: Callable[[str], None],
                      removing: bool, done_text: str, failed_text: str) -> None:
        """Скачать или удалить голос в фоне: кнопка занята, окно живо; итог — в блоке внизу, затем
        списки голосов и каталога заново."""
        self._changing[voice_id] = busy_label
        self._show_catalog_rows()

        def show(result: None | TtsError) -> None:
            del self._changing[voice_id]
            if isinstance(result, TtsError):
                self._show_status(failed_text.format(id=voice_id, error=result), STATUS_ERROR)
            else:
                self._show_status(done_text.format(id=voice_id), STATUS_SUCCESS)
            downloaded = voice_id if not removing and not isinstance(result, TtsError) else None
            self._request_voices(self._chosen_voice(), voice_id if removing else None, downloaded)
            self._request_catalog()

        self._ask_service(f"change {voice_id}", lambda: command(voice_id), show)

    @staticmethod
    def _status_label() -> Gtk.Label:
        """Блок итога: скрыт, пока пуст; цвет — класс success или error (STATUS_CSS)."""
        label = Gtk.Label(xalign=0.0, wrap=True, selectable=True)
        label.set_no_show_all(True)  # show_all окна не открывает пустой блок
        provider = Gtk.CssProvider()
        provider.load_from_data(STATUS_CSS)
        label.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        return label

    def _text_screen(self) -> Gtk.Box:
        """Экран «Озвучка текста»: стрелка назад, мусорка «Очистить», поле ввода, ползунок, ошибка,
        время и play/pause."""
        self.text_back_button = self._icon_button("go-previous-symbolic", "Назад",
                                                  self._leave_text)
        self.text_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR,  # длинное слово — по буквам
                                      left_margin=TEXT_PADDING, right_margin=TEXT_PADDING,
                                      top_margin=TEXT_PADDING, bottom_margin=TEXT_PADDING)
        buffer = self.text_view.get_buffer()
        buffer.connect("changed", self._on_text_changed)
        self._speaking_tag = buffer.create_tag(SPEAKING_TAG, background_rgba=self._speaking_color())
        self._speaking_mark = buffer.create_mark(SPEAKING_TAG, buffer.get_start_iter(), True)
        self._shown_sentence: tuple[int, int] | None = None  # TextState.sentence, уже в поле
        self.text_slider = SeekSlider(self._text_speaker.seek)
        self.text_scale = self.text_slider.scale
        self.text_error = self._status_label()
        self.text_error.get_style_context().add_class(STATUS_ERROR)
        self.text_play_button = self._button("", self._text_speaker.toggle_play_pause)
        self.text_position = Gtk.Label(xalign=0.0)
        self.text_clear_button = self._icon_button("user-trash-symbolic", "Очистить",
                                                   self._clear_text)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.pack_start(self.text_back_button, False, False, 0)
        header.pack_start(Gtk.Label(label=TEXT_SCREEN_TITLE, xalign=0.0), False, False, 0)
        header.pack_end(self.text_clear_button, False, False, 0)

        # EXTERNAL, а не NEVER: при NEVER поле требует от окна ширину, до которой его однажды
        # растянул перенесённый текст, и окно перестаёт сужаться; строки и так переносятся
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        scrolled.set_shadow_type(Gtk.ShadowType.IN)
        scrolled.add(self.text_view)

        # как ряд главного экрана: время слева, кнопка справа
        transport = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        transport.pack_start(self.text_position, False, False, 0)
        transport.pack_end(self.text_play_button, False, False, 0)

        screen = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=SCREEN_MARGIN)
        screen.pack_start(header, False, False, 0)
        screen.pack_start(scrolled, True, True, 0)
        screen.pack_start(self.text_scale, False, False, 0)
        screen.pack_start(self.text_error, False, False, 0)
        screen.pack_start(transport, False, False, 0)
        return screen

    def _open_text(self) -> None:
        """«Озвучить свой текст» — как переход в другую сессию: главный плеер встаёт на паузу и
        сам ничего не начинает, пока экран открыт (Player.open_text)."""
        self._player.open_text()
        self.stack.set_visible_child_name("text")
        self.text_view.grab_focus()

    def _clear_text(self) -> None:
        """Мусорка экрана: поле пустеет — через «changed» свой текст останавливается и
        становится empty, как при стирании руками; курсор остаётся в поле."""
        self.text_view.get_buffer().set_text("")
        self.text_view.grab_focus()

    def _leave_text(self) -> None:
        """Стрелка назад: звучащий свой текст встаёт на паузу. Из synthesizing — тоже paused:
        синтез идёт дальше, а готовое предложение не начинает звучать само; продолжает
        пользователь кнопкой play на этом экране. Главный плеер — снова в той сессии, что была
        активна до экрана, на той же позиции (Player.close_text)."""
        self._pause_text()
        self._player.close_text()
        self._show_main()

    def _pause_text(self) -> None:
        if self._text_speaker.state().status in SOUNDING_STATUSES:
            self._text_speaker.toggle_play_pause()

    def _toggle_main(self) -> None:
        """Play/pause главного экрана. Главный экран виден, только когда свой текст молчит
        (инвариант держит _leave_text), поэтому его кнопки и клик по строке свой текст не
        трогают."""
        self._player.toggle_play_pause()

    def _on_autoplay_toggled(self, button: Gtk.ToggleButton) -> None:
        """Клик пользователя по ⏩: положение пишется в файл плеера и применяется к плееру.
        Сбой записи — WARNING в лог, режим всё равно применяется: до перезапуска плеер ведёт
        себя как показано на кнопке. PlayerSettings.load не бросает (на порче — умолчания)."""
        prefs = replace(self._prefs.load(), autoplay=button.get_active())
        try:
            self._prefs.save(prefs)
        except SettingsError as e:
            log.warning("Автовоспроизведение не сохранено: %s", e)
        self._player.apply_prefs(prefs)

    def _show_autoplay(self, active: bool) -> None:
        """Показ состояния плеера: свой обработчик заблокирован, это не клик пользователя."""
        self.autoplay_button.handler_block(self._autoplay_handler)
        self.autoplay_button.set_active(active)
        self.autoplay_button.handler_unblock(self._autoplay_handler)

    def _on_text_changed(self, buffer: Gtk.TextBuffer) -> None:
        start, end = buffer.get_bounds()
        self._text_speaker.set_text(buffer.get_text(start, end, False))

    def _show_text(self, state: TextState) -> None:
        self.text_play_button.set_label(text_play_pause_label(state))
        self.text_play_button.set_sensitive(text_play_enabled(state))
        self.text_clear_button.set_sensitive(state.status != "empty")
        self.text_position.set_text(text_position_label(state))
        self.text_scale.set_sensitive(state.length_s > 0)
        self.text_slider.show(state.position_s, state.length_s)
        # ошибка бывает и при playing/paused: готовое доигрывает после сбоя синтеза
        self.text_error.set_text(state.error)
        self.text_error.set_visible(bool(state.error))
        self._show_sentence(state.sentence)
        self._text_status = state.status
        self._hold_media_keys()

    def _show_sentence(self, sentence: tuple[int, int] | None) -> None:
        """Звучащее предложение подсвечено фоном; поле прокручивается так, чтобы его начало было
        не у края. Подсветка видна без фокуса, не трогает курсор и выделение и не меняет текст:
        «changed» не приходит."""
        if sentence == self._shown_sentence:
            return
        self._shown_sentence = sentence
        buffer = self.text_view.get_buffer()
        start, end = buffer.get_bounds()
        buffer.remove_tag(self._speaking_tag, start, end)
        if sentence is None:
            return
        start = buffer.get_iter_at_offset(sentence[0])
        end = buffer.get_iter_at_offset(sentence[1])
        buffer.apply_tag(self._speaking_tag, start, end)
        buffer.move_mark(self._speaking_mark, start)
        self.text_view.scroll_to_mark(self._speaking_mark, SPEAKING_MARGIN, False, 0.0, 0.0)

    def _speaking_color(self) -> Gdk.RGBA:
        """Цвет выделения темы, полупрозрачный: текст читается и в светлой, и в тёмной теме."""
        found, color = self.text_view.get_style_context().lookup_color("theme_selected_bg_color")
        if not found:
            color = Gdk.RGBA(1.0, 0.8, 0.0, 1.0)
        color.alpha = SPEAKING_ALPHA
        return color

    def _open_settings(self) -> None:
        """Каждый вход читает настройки заново: несохранённое с прошлого раза не остаётся. Голоса
        TTS сервиса запрашиваются в фоне; до ответа в списке — голос настроек."""
        self._hide_status()
        loaded_prefs = self._prefs.load()
        self.tail_spin.set_value(loaded_prefs.tail)
        self.pause_others_check.set_active(loaded_prefs.pause_others)
        self.gap_spin.set_value(loaded_prefs.gap_ms)
        self.text_count_spin.set_value(loaded_prefs.text_cache_count)
        self.text_days_spin.set_value(loaded_prefs.text_cache_days)
        self.audio_count_spin.set_value(loaded_prefs.audio_cache_count)
        self.audio_days_spin.set_value(loaded_prefs.audio_cache_days)
        self._servers = list(loaded_prefs.servers)
        self._show_servers()
        self.server_entry.set_text("")
        self.speed_spin.set_value(loaded_prefs.speed)
        self._voices = []
        self._fill_combo(self.voice_combo, [loaded_prefs.voice], loaded_prefs.voice)
        self._fill_combo(self.speaker_combo, [str(loaded_prefs.speaker)], str(loaded_prefs.speaker))
        self._fill_combo(self.lang_combo, [loaded_prefs.lang], loaded_prefs.lang)
        self._request_voices(loaded_prefs.speech_voice, None, None)
        self._catalog = []
        self._show_catalog_rows()
        self._request_catalog()
        self.stack.set_visible_child_name("settings")

    def _fill_combo(self, combo: Gtk.ComboBoxText, ids: list[str], active: str) -> None:
        self._filling = True
        combo.remove_all()
        for item in ids:
            combo.append(item, item)
        combo.set_active_id(active)
        self._filling = False

    def _fill_speech(self, voice: Voice, speaker: int, lang: str) -> None:
        """Говорящие и языки выбранного голоса; speaker и lang — выбранные в них."""
        self._fill_combo(self.speaker_combo, [str(number) for number in range(voice.speakers)],
                         str(speaker))
        self._fill_combo(self.lang_combo, voice.langs, lang)

    def _on_voice_changed(self, combo: Gtk.ComboBoxText) -> None:
        """Другой голос в списке: говорящие и языки — его; выбранные остаются, пока они есть
        у нового голоса, иначе — первые (pick_voice)."""
        voice = next((v for v in self._voices if v.id == combo.get_active_id()), None)
        if self._filling or voice is None:
            return
        current = SpeechVoice(voice.id, int(self.speaker_combo.get_active_id()),
                              self.lang_combo.get_active_id(), self.speed_spin.get_value())
        picked = pick_voice([voice], current)
        self._fill_speech(voice, picked.speaker, picked.lang)

    def _ask_service(self, kind: str, work: Callable[[], object],
                     show: Callable[[object], None]) -> None:
        """work() — в фоновом потоке; её итог (или TtsError) — в show в главном цикле, если окно не
        уничтожено и запрос того же вида не задан заново."""
        self._requests[kind] = request = self._requests.get(kind, 0) + 1

        def fetch() -> None:
            try:
                result = work()
            except TtsError as error:
                result = error
            except Exception as error:  # поток не умирает молча: окно покажет причину
                log.exception("запрос %s к TTS сервису", kind)
                result = TtsError(f"{type(error).__name__}: {error}")
            GLib.idle_add(self._deliver, kind, request, show, result)

        threading.Thread(target=fetch, name=kind, daemon=True).start()

    def _deliver(self, kind: str, request: int, show: Callable[[object], None], result) -> bool:
        if request == self._requests[kind]:
            show(result)
        return GLib.SOURCE_REMOVE

    def _forget_requests(self, _window) -> None:
        """Окно уничтожено: ответы на ждущие запросы не показываются."""
        for kind in self._requests:
            self._requests[kind] += 1

    def _request_voices(self, wanted: SpeechVoice, removed: str | None, downloaded: str | None) -> None:
        """TtsClient.voices в фоне, ответ — в _show_voices. removed — голос, который только что
        удалили, downloaded — который только что скачали, или None."""
        self._ask_service("voices", self._tts.voices,
                          lambda result: self._show_voices(wanted, removed, downloaded, result))

    def _request_catalog(self) -> None:
        self._ask_service("catalog", self._tts.catalog, self._show_catalog)

    def _show_catalog(self, result: list[CatalogVoice] | TtsError) -> None:
        """Каталог — в список; сбой — строка ошибки, остальное экрана работает."""
        if isinstance(result, TtsError):
            self._show_status(CATALOG_FAILED_TEXT.format(error=result), STATUS_ERROR)
            return
        self._catalog = result
        self._show_catalog_rows()

    def _chosen_voice(self) -> SpeechVoice:
        """Голос, говорящий, язык и скорость, что выбраны на экране сейчас."""
        return SpeechVoice(self.voice_combo.get_active_id(), int(self.speaker_combo.get_active_id()),
                           self.lang_combo.get_active_id(), self.speed_spin.get_value())

    def _show_voices(self, wanted: SpeechVoice, removed: str | None, downloaded: str | None,
                     result: list[Voice] | TtsError) -> None:
        """Голоса сервиса — в список; нужного голоса нет — выбран тот, которым звучит синтез
        (pick_voice), и строка об этом: красная, а если нужный голос только что удалили, —
        пояснение. Сбой — строка ошибки, в списке остаётся прежний голос. Только что скачанный
        голос становится голосом плеера, если голоса настроек в сервисе нет (_adopt_voice)."""
        try:
            if isinstance(result, TtsError):
                raise result
            if downloaded is not None:
                wanted = self._adopt_voice(downloaded, result) or wanted
            chosen = pick_voice(result, wanted)
        except TtsError as error:
            self._show_status(VOICES_FAILED_TEXT.format(error=error), STATUS_ERROR)
            return
        self._voices = result
        self._fill_combo(self.voice_combo, [voice.id for voice in result], chosen.voice)
        self._fill_speech(next(v for v in result if v.id == chosen.voice), chosen.speaker, chosen.lang)
        if chosen.voice == wanted.voice:
            return
        if wanted.voice == removed:
            self._show_status(VOICE_REMOVED_USING_TEXT.format(chosen=wanted.voice, voice=chosen.voice),
                              STATUS_NOTE)
        else:
            self._show_status(VOICE_MISSING_TEXT.format(chosen=wanted.voice, voice=chosen.voice),
                              STATUS_ERROR)

    def _adopt_voice(self, downloaded: str, voices: list[Voice]) -> SpeechVoice | None:
        """Голоса настроек в сервисе нет (например, установщик не скачал голос) — скачанный голос
        становится голосом плеера: в файле настроек и в плеере, говорящий и язык — его (pick_voice).
        Голос настроек есть — выбор пользователя остаётся, None. Файл не читается или не пишется —
        строка в журнал, None: итог скачивания показывается как обычно."""
        try:
            prefs = self._prefs.load()
            if any(voice.id == prefs.voice for voice in voices):
                return None
            adopted = pick_voice(voices, replace(prefs.speech_voice, voice=downloaded))
            prefs = replace(prefs, voice=adopted.voice, speaker=adopted.speaker, lang=adopted.lang)
            self._prefs.save(prefs)
        except (SettingsError, TtsError) as error:
            log.warning("скачанный голос %s не стал голосом плеера: %s", downloaded, error)
            return None
        self._player.apply_prefs(prefs)
        return adopted

    def _track_up(self) -> None:
        """▲: окно дорожек на одно сообщение старше; у верхнего края — страница назад."""
        if self._track.up():
            self._player.older()
        self._show_state(self._player.state())

    def _track_down(self) -> None:
        self._track.down()
        self._show_state(self._player.state())

    def _save_settings(self) -> None:
        """Хвост, флажок паузы, пауза до и после речи, сроки хранения, список серверов, голос и
        скорость, говорящий и язык — в файл плеера и в плеер. Адрес TTS сервиса остаётся из файла.
        Экран остаётся, итог — в блоке внизу."""
        try:
            self.tail_spin.update()  # набранный текст без потери фокуса
            self.gap_spin.update()
            for spin in (self.text_count_spin, self.text_days_spin,
                         self.audio_count_spin, self.audio_days_spin):
                spin.update()
            self.speed_spin.update()
            prefs = replace(self._prefs.load(),
                            tail=self.tail_spin.get_value_as_int(),
                            autoplay=self.autoplay_button.get_active(),
                            pause_others=self.pause_others_check.get_active(),
                            gap_ms=self.gap_spin.get_value_as_int(),
                            text_cache_count=self.text_count_spin.get_value_as_int(),
                            text_cache_days=self.text_days_spin.get_value_as_int(),
                            audio_cache_count=self.audio_count_spin.get_value_as_int(),
                            audio_cache_days=self.audio_days_spin.get_value_as_int(),
                            servers=tuple(self._servers),
                            voice=self.voice_combo.get_active_id(),
                            speaker=int(self.speaker_combo.get_active_id()),
                            lang=self.lang_combo.get_active_id(),
                            # стрелка даёт 1.9000000000000001: округляем до знаков спина
                            speed=round(self.speed_spin.get_value(), self.SPEED_DIGITS))
            self._prefs.save(prefs)
            self._player.apply_prefs(prefs)
        except SettingsError as e:
            self._show_status(str(e), STATUS_ERROR)
            return
        self._show_status(SAVED_TEXT, STATUS_SUCCESS)

    def _clear_status_classes(self) -> Gtk.StyleContext:
        context = self.settings_status.get_style_context()
        for name in (STATUS_SUCCESS, STATUS_ERROR, STATUS_NOTE):
            context.remove_class(name)
        return context

    def _show_status(self, text: str, kind: str) -> None:
        self._cancel_status_hide()
        self._clear_status_classes().add_class(kind)
        self.settings_status.set_text(text)
        self.settings_status.show()
        if kind == STATUS_SUCCESS:
            self._status_hide_id = GLib.timeout_add(self.SAVED_HIDE_MS, self._on_status_timeout)

    def _hide_status(self) -> None:
        self._cancel_status_hide()
        self._clear_status_classes()
        self.settings_status.set_text("")
        self.settings_status.hide()

    def _cancel_status_hide(self) -> None:
        if self._status_hide_id:
            GLib.source_remove(self._status_hide_id)
            self._status_hide_id = 0

    def _on_status_timeout(self) -> bool:
        self._status_hide_id = 0  # источник снимает SOURCE_REMOVE, remove не нужен
        self._hide_status()
        return GLib.SOURCE_REMOVE

    def _show_main(self) -> None:
        self.stack.set_visible_child_name("main")

    def _hold_media_keys(self) -> None:
        if self._media_keys is None:
            return
        text = self._text_status in SOUNDING_STATUSES + MARKED_STATUSES
        self._media_keys.hold(text or self._main_status in MAIN_HOLD_STATUSES)

    def _on_media_key(self, key: str) -> None:
        if key == PLAY_KEY:
            self._toggle_visible()
        elif key == PAUSE_KEY:
            self._pause_visible()

    def _on_key_press(self, _window, event: Gdk.EventKey) -> bool:
        """Пробел — play/pause видимого экрана; в поле ввода и на настройках — как обычно. Esc во
        время перетаскивания папки — отмена: папка возвращается на место."""
        if event.keyval == Gdk.KEY_Escape and self._dragged is not None:
            self._end_drag()
            self._dropped = True  # отпускание кнопки после отмены — тоже не щелчок
            return True
        if event.keyval != Gdk.KEY_space or event.state & SPACE_MODIFIERS:
            return False
        if self.stack.get_visible_child_name() == "settings":
            return False
        if isinstance(self.get_focus(), (Gtk.TextView, Gtk.Editable)):
            return False
        self._toggle_visible()
        return True

    def _toggle_visible(self) -> None:
        if self.stack.get_visible_child_name() == "text":
            self._text_speaker.toggle_play_pause()
        else:
            self._toggle_main()

    def _pause_visible(self) -> None:
        if self.stack.get_visible_child_name() == "text":
            self._pause_text()
        elif self._main_status == "playing":
            self._toggle_main()

    def _show_state(self, state: PlayerState) -> None:
        self._main_status = state.status
        self._hold_media_keys()
        self.position_label_widget.set_text(position_label(state))
        self.play_pause_button.set_label(play_pause_label(state))
        self.play_pause_button.set_sensitive(play_pause_enabled(state))
        self.stop_button.set_sensitive(stop_enabled(state))
        self.scale.set_sensitive(state.current is not None)
        self.slider.show(state.position_s, state.length_s)
        self._show_autoplay(state.autoplay)
        # сбой синтеза сообщения (TTS сервис): строка, пока следующее предложение не готово
        self.main_error.set_text(state.error)
        self.main_error.set_visible(bool(state.error))
        self._shown_messages = state.messages
        self._show_rows(tree_rows(state, self._track))
        self._show_bar(track_bar(state, self._track))

    def _on_row_activated(self, _list, row: Gtk.ListBoxRow) -> None:
        """Клик по заголовку закрытой папки открывает её сессию, открытой — закрывает; клик по
        дорожке сразу играет её. Отпущенная после перетаскивания папка — не клик."""
        if self._dropped:
            self._dropped = False
            return
        item = self._shown_rows[row.get_index()]
        if isinstance(item, MessageRow):
            self._player.play_message(self._shown_messages[item.index])
        elif item.open:
            self._player.close_session()
        else:
            self._player.select_session(item.id)

    def _row_index_at(self, y: int) -> int | None:
        row = self.tree.get_row_at_y(y)
        return None if row is None else row.get_index()

    def _on_tree_press(self, _tree, event: Gdk.EventButton) -> bool:
        """Левая кнопка на заголовке папки запоминает её: дальше порога — перетаскивание. Само
        нажатие дальше обрабатывает дерево (щелчок по строке)."""
        self._pressed = None
        self._dropped = False
        index = self._row_index_at(int(event.y))
        if event.button == 1 and index is not None and self._shown_rows:
            item = self._shown_rows[index]
            if isinstance(item, SessionRow):
                self._pressed = (item.id, event.y)
        return False

    def _on_tree_motion(self, _tree, event: Gdk.EventMotion) -> bool:
        if self._pressed is None:
            return False
        if self._dragged is None:
            threshold = self.tree.get_settings().get_property("gtk-dnd-drag-threshold")
            if abs(event.y - self._pressed[1]) < threshold:
                return False
            self._start_drag(self._pressed[0])
        self.aim(event.y)
        return True

    def _on_tree_release(self, _tree, event: Gdk.EventButton) -> bool:
        """Отпускание: тащили — папка встаёт в промежуток под полосой, и строка под указателем
        не щёлкается."""
        self._pressed = None
        if event.button != 1 or self._dragged is None:
            return False
        session_id, gap = self._dragged, self._drop_gap
        self._end_drag()
        self._dropped = True  # дерево обработает это же отпускание следом: щелчок не нужен
        GLib.idle_add(self._forget_drop)
        if gap is not None:
            self._player.move_session(session_id, gap)
        return False

    def _forget_drop(self) -> bool:
        self._dropped = False
        return False

    def _start_drag(self, session_id: str) -> None:
        self._dragged = session_id
        self._lift()
        window = self.tree.get_window()
        if window is not None:
            window.set_cursor(Gdk.Cursor.new_from_name(window.get_display(), "grabbing"))

    def _end_drag(self) -> None:
        """Конец перетаскивания: отпустили или Esc. Папка снова в списке, полосы нет."""
        self._pressed = None
        self._dragged = None
        self._drop_gap = None
        self._lift()
        self._mark_gap()
        window = self.tree.get_window()
        if window is not None:
            window.set_cursor(None)

    def _lift(self) -> None:
        """Взятая папка (у открытой — и её дорожки) уходит из списка, пока её тащат."""
        hidden = [] if self._dragged is None or not self._shown_rows else dragged_rows(
            self._shown_rows, self._dragged)
        rows = self.tree.get_children()
        for index, row in enumerate(rows):
            row.set_visible(index not in hidden)
        self._visible = [i for i in range(len(rows)) if i not in hidden]

    def aim(self, y: float) -> None:
        """Указатель с папкой на высоте y дерева: между папками, куда она встанет, — полоса,
        строки раздвигаются. Выше первой строки — в начало, ниже последней — в конец."""
        rest = self._rest()
        gap = None
        if rest:
            first = self.tree.get_row_at_index(self._visible[0]).get_allocation()
            row = self.tree.get_row_at_y(int(y)) if y >= first.y else None
            index, lower = (0, False) if y < first.y else (None, False)
            if row is not None and row.get_index() in self._visible:
                allocation = row.get_allocation()
                lower = y >= allocation.y + allocation.height / 2
                index = self._visible.index(row.get_index())
            gap = drop_gap(rest, index, lower)
        if gap != self._drop_gap:
            self._drop_gap = gap
            self._mark_gap()

    def _rest(self) -> list[SessionRow | MessageRow]:
        """Строки дерева без взятой папки; не тащат — пусто."""
        if self._dragged is None or not self._shown_rows:
            return []
        return [self._shown_rows[i] for i in self._visible if i < len(self._shown_rows)]

    def _mark_gap(self) -> None:
        for row in self.tree.get_children():
            style = row.get_style_context()
            style.remove_class(DROP_ABOVE)
            style.remove_class(DROP_BELOW)
        rest = self._rest()
        if self._drop_gap is None or not rest:
            return
        index, above = gap_row(rest, self._drop_gap)
        style = self.tree.get_row_at_index(self._visible[index]).get_style_context()
        style.add_provider(self._drop_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        style.add_class(DROP_ABOVE if above else DROP_BELOW)

    def _show_rows(self, items: list[SessionRow | MessageRow]) -> None:
        """Дерево перестраивается, только когда строки изменились, а не на каждый тик."""
        if items == self._shown_rows:
            return
        self._shown_rows = items
        focused = self.tree.get_focus_child()  # строка с фокусом клавиатуры или None
        focused_index = None if focused is None else focused.get_index()
        for child in self.tree.get_children():
            self.tree.remove(child)
        for item in items:
            line = self._message_row(item) if isinstance(item, MessageRow) else self._folder_row(item)
            self.tree.add(line)
        self.tree.show_all()
        if self._dragged is not None:  # перестройка во время перетаскивания: папки нет, полоса на месте
            if not any(isinstance(i, SessionRow) and i.id == self._dragged for i in items):
                self._end_drag()  # взятую сессию убрали
            else:
                self._lift()
                self._mark_gap()
        if focused_index is not None and items:
            self._restore_focus(items, focused_index)

    def _restore_focus(self, items: list[SessionRow | MessageRow], focused_index: int) -> None:
        """Перестройка уничтожила строку с фокусом: фокус — на строку текущего сообщения, без
        него — на заголовок открытой папки, без неё — на ту же позицию (не дальше последней),
        чтобы стрелки и Enter работали."""
        current = [i for i, item in enumerate(items) if isinstance(item, MessageRow) and item.current]
        opened = [i for i, item in enumerate(items) if isinstance(item, SessionRow) and item.open]
        index = (current or opened or [min(focused_index, len(items) - 1)])[0]
        self.tree.get_row_at_index(index).grab_focus()

    @staticmethod
    def _bold(label: Gtk.Label) -> None:
        attributes = Pango.AttrList()
        attributes.insert(Pango.attr_weight_new(Pango.Weight.BOLD))
        label.set_attributes(attributes)

    def _folder_row(self, item: SessionRow) -> Gtk.Box:
        """▾/▸, значок папки, «проект · id» (открытая — жирным), справа ссылка «[ удалить ]», у
        Щелчок по ссылке
        строку не активирует: папка не открывается и не закрывается."""
        arrow = Gtk.Label(label=FOLDER_OPEN_ARROW if item.open else FOLDER_CLOSED_ARROW)
        icon = Gtk.Image.new_from_icon_name(
            FOLDER_OPEN_ICON if item.open else FOLDER_CLOSED_ICON, Gtk.IconSize.MENU)
        title = Gtk.Label(label=item.title, xalign=0.0, ellipsize=Pango.EllipsizeMode.END)
        if item.open:
            self._bold(title)
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, margin=4)
        line.pack_start(arrow, False, False, 0)
        line.pack_start(icon, False, False, 0)
        line.pack_start(title, True, True, 0)
        line.pack_end(self._session_link(item), False, False, 0)
        return line

    def _show_bar(self, bar: TrackBar) -> None:
        """Колонка справа: стрелки пересоздаются и точки перерисовываются, только когда изменились.
        Недоступная стрелка — бледная, щелчок по ней ничего не делает."""
        if bar == self.shown_bar:
            return
        self.shown_bar = bar
        for slot, name, text, tip, command in (
                (self._up_slot, TRACK_UP, TRACK_UP_LINK, TRACK_UP_TIP, self._track_up if bar.up else None),
                (self._down_slot, TRACK_DOWN, TRACK_DOWN_LINK, TRACK_DOWN_TIP,
                 self._track_down if bar.down else None)):
            for child in slot.get_children():
                slot.remove(child)
            link = self._link(name, text, tip, command)
            link.get_child().set_xalign(0.5)
            slot.pack_start(link, True, True, 0)
            slot.show_all()
        self.track_dots.queue_draw()

    def _draw_dots(self, area: Gtk.DrawingArea, cr) -> bool:
        """Точки сообщений открытой папки столбиком по центру колонки, старые сверху: в окне
        дорожек — цветом текста, за окном — бледные, текущее — цветом выделения темы."""
        dots = self.shown_bar.dots if self.shown_bar is not None else ()
        if not dots:
            return False
        width, height = area.get_allocated_width(), area.get_allocated_height()
        step = min(DOT_STEP, height / len(dots))
        radius = max(min(DOT_RADIUS, step / 2 - 0.5), 0.5)
        top = (height - step * len(dots)) / 2 + step / 2
        style = area.get_style_context()
        text = style.get_color(Gtk.StateFlags.NORMAL)
        found, selected = style.lookup_color("theme_selected_bg_color")
        for index, dot in enumerate(dots):
            color = selected if dot == DOT_CURRENT and found else text
            alpha = DOT_HIDDEN_ALPHA if dot == DOT_HIDDEN else 1.0
            cr.set_source_rgba(color.red, color.green, color.blue, alpha)
            cr.arc(width / 2, top + index * step, radius, 0, 2 * math.pi)
            cr.fill()
        return False

    def _session_link(self, item: SessionRow) -> Gtk.EventBox:
        """«[ удалить ]» спрашивает подтверждение (_confirm_remove), и только «Удалить» в нём
        убирает сессию из списка (Player.remove_session), даже если её чат ещё открыт. Вид — цвет ссылки
        из темы без подчёркивания (состояние LINK, а не <a>: у <a> GTK3 подчёркивает), щелчок принимает EventBox поверх текста: нажатие и отпускание не
        доходят до строки списка, и папка не открывается и не закрывается."""
        return self._link(SESSION_LINK, REMOVE_SESSION_LINK, REMOVE_SESSION_TIP,
                          lambda: self._confirm_remove(item))

    def _link(self, name: str, text: str, tip: str,
              command: Callable[[], None] | None) -> Gtk.EventBox:
        """Ссылка в строке папки или колонке ▲ ▼ (см. _session_link); command None — недоступна: бледная, щелчок
        поглощается и ничего не делает."""
        label = Gtk.Label(label=text, xalign=1.0)
        link = Gtk.EventBox(above_child=True)  # своё окно: курсор только над ссылкой
        link.set_name(name)
        link.add(label)
        link.set_tooltip_text(tip)
        link.connect("button-press-event", self._on_link_press)
        action = command or (lambda: None)
        link.connect("button-release-event",
                     lambda _box, event: self._on_link_release(event, action))
        if command is None:
            label.set_sensitive(False)
        else:
            label.set_state_flags(Gtk.StateFlags.LINK, False)
            link.connect("realize", self._on_link_realize)
        return link

    def _confirm_remove(self, item: SessionRow) -> None:
        self._confirm_removal(REMOVE_SESSION_QUESTION.format(title=item.title),
                              REMOVE_SESSION_DETAIL, lambda: self._player.remove_session(item.id))

    def _confirm_removal(self, question: str, detail: str, remove: Callable[[], None]) -> None:
        """Окно «Удалить …?» поверх плеера: «Удалить» — remove, «Отмена», Esc и крестик — ничего.
        Не блокирует главный цикл: ответ приходит в response, окно держится в remove_dialog, пока
        открыто. По умолчанию (Enter) — «Отмена»."""
        dialog = Gtk.MessageDialog(transient_for=self, modal=True,
                                   message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE, text=question)
        dialog.format_secondary_text(detail)
        dialog.add_button(REMOVE_SESSION_CANCEL, Gtk.ResponseType.CANCEL)
        accept = dialog.add_button(REMOVE_SESSION_ACCEPT, Gtk.ResponseType.ACCEPT)
        accept.get_style_context().add_class("destructive-action")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.connect("response", self._on_remove_response, remove)
        self.remove_dialog = dialog
        dialog.show_all()

    def _on_remove_response(self, dialog: Gtk.MessageDialog, response: int,
                            remove: Callable[[], None]) -> None:
        self.remove_dialog = None
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT:
            remove()

    @staticmethod
    def _on_link_press(_box, event: Gdk.EventButton) -> bool:
        """Нажатие левой — ссылки: строке списка не передаётся."""
        return event.button == Gdk.BUTTON_PRIMARY

    @staticmethod
    def _on_link_release(event: Gdk.EventButton, command: Callable[[], None]) -> bool:
        if event.button != Gdk.BUTTON_PRIMARY:
            return False
        command()
        return True

    @staticmethod
    def _on_link_realize(box: Gtk.EventBox) -> None:
        """Над ссылкой — курсор-рука, как над ссылкой в браузере."""
        display = box.get_display()
        box.get_window().set_cursor(Gdk.Cursor.new_from_name(display, "pointer"))

    def _message_row(self, item: MessageRow) -> Gtk.Box:
        """С отступом под заголовком папки: первые слова, справа время и длительность."""
        title = Gtk.Label(label=item.title, xalign=0.0, ellipsize=Pango.EllipsizeMode.END)
        time_label = Gtk.Label(label=item.time, xalign=1.0)
        duration = Gtk.Label(label=item.duration, xalign=1.0)
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, margin=4,
                       margin_start=self.TRACK_INDENT)
        line.pack_start(title, True, True, 0)
        line.pack_end(duration, False, False, 0)
        line.pack_end(time_label, False, False, 0)
        for label in (title, time_label, duration):
            if item.current:
                self._bold(label)
            if item.heard:
                label.get_style_context().add_class(Gtk.STYLE_CLASS_DIM_LABEL)
        return line

    @property
    def refreshing(self) -> bool:
        """Таймер обновления позиции запущен (окно видно)."""
        return self._refresh_id != 0

    def _on_delete(self, _window, _event) -> bool:
        self.hide()
        return True

    def _on_show(self, _window) -> None:
        self._show_state(self._player.state())
        self._show_text(self._text_speaker.state())
        if not self._refresh_id:
            self._refresh_id = GLib.timeout_add(self.REFRESH_MS, self._refresh)

    def _on_hide(self, _window) -> None:
        self.slider.end_drag()
        self.text_slider.end_drag()
        if self._refresh_id:
            GLib.source_remove(self._refresh_id)
            self._refresh_id = 0

    def _refresh(self) -> bool:
        self._show_state(self._player.state())
        self._show_text(self._text_speaker.state())
        return GLib.SOURCE_CONTINUE


def tray_menu(quit_app: Callable[[], None]) -> Gtk.Menu:
    """Меню правого клика по значку: «Выход» — quit_app (выход из главного цикла)."""
    menu = Gtk.Menu()
    item = Gtk.MenuItem(label="Выход")
    item.connect("activate", lambda _item: quit_app())
    menu.append(item)
    menu.show_all()
    return menu


def tray_click(window: Gtk.Window, button: int, time: int) -> None:
    """Левый клик по значку: окно показывается и встаёт поверх остальных, даже если уже открыто.

    Время клика нужно оконному менеджеру: без него запрет перехвата фокуса оставляет окно позади.
    """
    if button != Gdk.BUTTON_PRIMARY:
        return
    window.present_with_time(time)


class TrayIcon:
    """Значок в трее: левый клик поднимает окно поверх остальных, правый — меню с «Выход».

    XApp.StatusIcon, если библиотека есть (Cinnamon, MATE, Xfce); иначе Gtk.StatusIcon — в macOS
    он в строке меню."""
    NAME = "tts-player"
    TOOLTIP = "TTS Player"

    def __init__(self, window: Gtk.Window, quit_app: Callable[[], None]) -> None:
        self._window = window
        self._menu = tray_menu(quit_app)
        if XApp is not None:
            self._icon = XApp.StatusIcon()
            self._icon.set_name(self.NAME)
            self._icon.set_icon_name(APP_ICON)
            self._icon.set_tooltip_text(self.TOOLTIP)
            self._icon.set_secondary_menu(self._menu)
            self._icon.connect("activate", self._on_activate)
            self._icon.set_visible(True)
            return
        self._icon = Gtk.StatusIcon.new_from_icon_name(APP_ICON)
        self._icon.set_title(self.TOOLTIP)
        self._icon.set_tooltip_text(self.TOOLTIP)
        self._icon.connect("activate", self._on_gtk_activate)
        self._icon.connect("popup-menu", self._on_gtk_popup)
        self._icon.set_visible(True)

    def _on_activate(self, _icon, button: int, time: int) -> None:
        tray_click(self._window, button, time)

    def _on_gtk_activate(self, _icon) -> None:
        tray_click(self._window, Gdk.BUTTON_PRIMARY, Gtk.get_current_event_time())

    def _on_gtk_popup(self, icon, button: int, time: int) -> None:
        self._menu.popup(None, None, Gtk.StatusIcon.position_menu, icon, button, time)
