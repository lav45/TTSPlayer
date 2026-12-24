"""Модель отображения: PlayerState и TextState -> то, что показывает окно. Без Gtk."""
import os
import time
from dataclasses import dataclass

from tts_player.model import Message
from tts_player.player import PlayerState
from tts_player.server_address import parse_server_address
from tts_player.sessions import SessionKey
from tts_player.text_speaker import SOUNDING_STATUSES, TextState
from tts_player.tts_client import CatalogVoice

NO_PROJECT = "—"
NO_TEXT = "нет текста"  # сервер текста не отдал (Message.no_text)
TITLE_WORDS = 8
CUT_MARK = "…"
SIZE_UNITS = ("Б", "КБ", "МБ", "ГБ")
SIZE_STEP = 1024
DOWNLOAD_ACTION = "Скачать"
REMOVE_ACTION = "Удалить"


@dataclass(frozen=True)
class MessageRow:
    """Дорожка внутри открытой папки сессии."""
    title: str  # первые слова текста; без текста — проект
    time: str  # "HH:MM:SS" прихода
    duration: str  # "M:SS"
    current: bool
    heard: bool
    index: int  # место сообщения в PlayerState.messages


def format_seconds(seconds: float) -> str:
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _start_time(message: Message) -> str:
    """Время — прихода задачи хука: оно есть с появления строки и не прыгает ни с первым
    предложением, ни с переозвучкой. Без него (сообщения тестов) — первое предложение."""
    if message.received_at is not None:
        stamp = message.received_at
    elif message.sentences:
        stamp = message.sentences[0].recv_ns / 1e9
    else:
        return "--:--:--"
    return time.strftime("%H:%M:%S", time.localtime(stamp))


def _project(message: Message) -> str:
    name = os.path.basename((message.project or "").rstrip("/"))
    return name or NO_PROJECT


def _subject(message: Message) -> str:
    """Сервер текста не отдал — NO_TEXT; заголовок сервера (title) — он; без него — первые TITLE_WORDS
    слов текста одной строкой; без текста — проект."""
    if message.no_text:
        return NO_TEXT
    if message.title:
        return message.title
    words = (message.text or "").split()
    if not words:
        return _project(message)
    subject = " ".join(words[:TITLE_WORDS])
    return subject + CUT_MARK if len(words) > TITLE_WORDS else subject


@dataclass(frozen=True)
class SessionRow:
    """Заголовок папки сессии: открыта — активна; id — сессия плеера (сервер и session_id), её окно
    передаёт ядру (select_session, remove_session, move_session)."""
    title: str  # "<project> · <id[:8]>"; project пуст — NO_PROJECT
    open: bool
    id: SessionKey


def rows(state: PlayerState) -> list[MessageRow]:
    """Дорожки открытой сессии (сообщения состояния) по порядку."""
    return [
        MessageRow(
            title=_subject(m),
            time=_start_time(m),
            duration=format_seconds(length_s),
            current=m is state.current,
            heard=m.heard,
            index=index,
        )
        for index, (m, length_s) in enumerate(zip(state.messages, state.lengths))
    ]


def session_rows(state: PlayerState) -> list[SessionRow]:
    return [
        SessionRow(
            title=f"{session.project or NO_PROJECT} · {session.id[:8]}",
            open=session.key == state.active,
            id=session.key,
        )
        for session in state.sessions
    ]


class TrackWindow:
    """Окно дорожек открытой папки: не больше state.tail сообщений подряд (хвост очереди из
    настроек). Обычно — последние; ▲ (up) сдвигает окно на одно сообщение старше, ▼ (down) — на
    одно новее. Сдвинутое окно держится за своё верхнее сообщение: новые его не двигают. Текущее,
    сменившееся и ушедшее за окно (автопереход, клик), возвращает окно к себе. Другая папка, ▼ до
    конца или пропавшее верхнее сообщение — снова последние. ▲ у верхнего края загруженного,
    пока у сессии есть страницы назад (state.older), просит страницу (up возвращает True — окно
    зовёт Player.older): когда она придёт, окно сдвинется на одно сообщение, как от ▲."""

    def __init__(self) -> None:
        self._top: Message | None = None  # верхнее сообщение сдвинутого окна; None — последние
        self._session: SessionKey | None = None
        self._current: Message | None = None
        self._waiting: int | None = None  # ▲ у края: ждёт страницу назад; число сообщений при просьбе
        self._messages: list[Message] = []
        self._tail = 0
        self._shown = range(0)

    @staticmethod
    def _index(messages: list[Message], message: Message | None) -> int | None:
        return next((i for i, m in enumerate(messages) if m is message), None)

    def frame(self, state: PlayerState) -> range:
        """Места показываемых сообщений в state.messages."""
        if state.active != self._session:
            self._session = state.active
            self._top = None
            self._waiting = None
            self._current = None
        messages, tail = state.messages, state.tail
        last = max(len(messages) - tail, 0)  # начало окна последних
        top = None if self._top is None else self._index(messages, self._top)
        start = last if top is None else min(top, last)
        if self._waiting is not None and len(messages) > self._waiting and start > 0:  # пришла страница назад
            self._waiting = None
            start -= 1
        if state.current is not self._current:
            self._current = state.current
            index = self._index(messages, state.current)
            if index is not None and index < start:
                start = index
            elif index is not None and index >= start + tail:
                start = min(index - tail + 1, last)
        self._top = None if start >= last else messages[start]
        self._messages, self._tail = messages, tail
        self._shown = range(start, min(start + tail, len(messages)))
        return self._shown

    def can_up(self, state: PlayerState) -> bool:
        """Выше окна есть загруженные сообщения или у сессии на сервере есть страницы назад (state.older).
        Очередь держит не больше хвоста (MessageQueue.trim): длина загруженного о сессии не говорит."""
        return self._shown.start > 0 or state.older

    def can_down(self) -> bool:
        return self._shown.start < len(self._messages) - self._tail

    def up(self) -> bool:
        """▲: окно на одно сообщение старше. True — окно у верхнего края загруженного: нужна
        страница назад (Player.older)."""
        if self._shown.start > 0:
            self._top = self._messages[self._shown.start - 1]
            return False
        self._waiting = len(self._messages)
        return True

    def down(self) -> None:
        """▼: окно на одно сообщение новее; дошло до последних — снова держится за конец."""
        self._waiting = None
        start = self._shown.start + 1
        self._top = None if start >= len(self._messages) - self._tail else self._messages[start]


DOT_SHOWN = "shown"  # сообщение в окне дорожек
DOT_HIDDEN = "hidden"  # за окном: ▲ ▼ до него доведут
DOT_CURRENT = "current"  # текущее (звучит, на паузе), в окне или нет
DOT_LIMIT = 10  # точек не больше: точка — доля очереди, а не сообщение


@dataclass(frozen=True)
class TrackBar:
    """Колонка справа от списка, как полоса прокрутки: ▲ сверху, ▼ снизу, между ними точки очереди
    открытой папки, старые сверху: до DOT_LIMIT сообщений — по точке на сообщение, больше — точка
    на долю очереди (где окно и текущее: сверху, посередине, снизу). Нет открытой — стрелки недоступны, точек нет."""
    up: bool = False  # ▲ доступна (TrackWindow.can_up)
    down: bool = False  # ▼ доступна (TrackWindow.can_down)
    dots: tuple[str, ...] = ()  # DOT_SHOWN, DOT_HIDDEN, DOT_CURRENT сверху вниз, не больше DOT_LIMIT


def track_bar(state: PlayerState, track: TrackWindow) -> TrackBar:
    """Колонка ▲ точки ▼ для окна дорожек track (frame — тот же, что у tree_rows)."""
    if state.active is None:
        return TrackBar()
    shown = track.frame(state)
    messages = state.messages
    count = min(len(messages), DOT_LIMIT)
    dots = []
    for dot in range(count):  # точка — доля очереди: сообщений больше DOT_LIMIT — по несколько на точку
        part = range(dot * len(messages) // count, (dot + 1) * len(messages) // count)
        if any(messages[index] is state.current for index in part):
            dots.append(DOT_CURRENT)
        elif part.start < shown.stop and shown.start < part.stop:
            dots.append(DOT_SHOWN)
        else:
            dots.append(DOT_HIDDEN)
    return TrackBar(track.can_up(state), track.can_down(), tuple(dots))


def tree_rows(state: PlayerState, track: TrackWindow | None = None) -> list[SessionRow | MessageRow]:
    """Папки сессий по порядку списка; дорожки — сразу за заголовком открытой: все или, с track,
    только его окно."""
    tree: list[SessionRow | MessageRow] = []
    for folder in session_rows(state):
        tree.append(folder)
        if not folder.open:
            continue
        tracks = rows(state)
        if track is not None:
            shown = track.frame(state)
            tracks = tracks[shown.start:shown.stop]
        tree += tracks
    return tree


def drop_gap(items: list[SessionRow | MessageRow], row_index: int | None,
             lower_half: bool) -> int:
    """Промежуток между папками под указателем при перетаскивании: 0 — перед первой папкой,
    число папок — после последней. items — дерево без перетаскиваемой папки (dragged_rows), так
    что промежуток — её место в списке сессий. Над папкой — промежуток над ней (верхняя половина строки) или
    под ней (нижняя); над дорожкой открытой — за открытой; ниже последней строки (None) — в конце."""
    folders = [i for i, item in enumerate(items) if isinstance(item, SessionRow)]
    if row_index is None or row_index >= len(items):
        return len(folders)
    above = sum(1 for i in folders if i < row_index)
    if isinstance(items[row_index], SessionRow):
        return above + (1 if lower_half else 0)
    return above


def dragged_rows(items: list[SessionRow | MessageRow], dragged: SessionKey) -> list[int]:
    """Строки дерева, что уходят из списка, пока папку dragged тащат: её заголовок и, у открытой,
    её дорожки. Промежутки между оставшимися папками — места списка сессий для неё."""
    start = next(i for i, item in enumerate(items) if isinstance(item, SessionRow) and item.id == dragged)
    end = start + 1
    while end < len(items) and isinstance(items[end], MessageRow):
        end += 1
    return list(range(start, end))


def gap_row(items: list[SessionRow | MessageRow], gap: int) -> tuple[int, bool]:
    """Строка дерева, у края которой рисуется промежуток gap, и край: True — верхний (над папкой
    номер gap), False — нижний (под последней строкой дерева)."""
    folders = [i for i, item in enumerate(items) if isinstance(item, SessionRow)]
    if gap < len(folders):
        return folders[gap], True
    return len(items) - 1, False


@dataclass(frozen=True)
class CatalogRow:
    """Голос каталога на экране настроек."""
    id: str
    size: str  # "123 МБ"
    installed: bool
    action: str  # у установленного — удалить, у неустановленного — скачать


class ServerListed(Exception):
    """«Добавить» адрес, который уже в списке серверов: текст — строка для окна."""


def with_server(servers: list[str], address: str) -> list[str]:
    """Список серверов после «Добавить»: адрес без пробелов по краям в конце списка. Не http://хост:порт —
    ValueError с причиной; уже в списке — ServerListed; список прежний."""
    address = address.strip()
    parse_server_address(address)
    if address in servers:
        raise ServerListed(f"{address} уже в списке")
    return [*servers, address]


def format_size(size: int) -> str:
    """Размер в старшей единице до 1024: гигабайты — с десятой, остальное — целым."""
    value = float(size)
    unit = 0
    while value >= SIZE_STEP and unit < len(SIZE_UNITS) - 1:
        value /= SIZE_STEP
        unit += 1
    number = f"{value:.1f}" if SIZE_UNITS[unit] == "ГБ" else f"{value:.0f}"
    return f"{number} {SIZE_UNITS[unit]}"


def catalog_rows(catalog: list[CatalogVoice]) -> list[CatalogRow]:
    return [
        CatalogRow(voice.id, format_size(voice.bytes), voice.installed,
                   REMOVE_ACTION if voice.installed else DOWNLOAD_ACTION)
        for voice in catalog
    ]


def _clock(position_s: float, length_s: float) -> str:
    return f"{format_seconds(position_s)} / {format_seconds(length_s)}"


def position_label(state: PlayerState) -> str:
    return _clock(state.position_s, state.length_s)


def play_pause_label(state: PlayerState) -> str:
    """Кнопка play/pause: при воспроизведении — пауза, иначе — play."""
    return "⏸" if state.status == "playing" else "⏵"


def play_pause_enabled(state: PlayerState) -> bool:
    """Нажатию есть что делать: есть текущее или хоть одно сообщение — без текущего
    играет последнее (toggle_play_pause)."""
    return state.current is not None or bool(state.messages)


def stop_enabled(state: PlayerState) -> bool:
    """Кнопке ⏹ есть что снимать: есть текущее (Player.stop)."""
    return state.current is not None


def text_position_label(state: TextState) -> str:
    return _clock(state.position_s, state.length_s)


def text_play_pause_label(state: TextState) -> str:
    """Кнопка экрана «Озвучка текста»: звучит или вот-вот зазвучит (синтез после play) — пауза."""
    return "⏸" if state.status in SOUNDING_STATUSES else "⏵"


def text_play_enabled(state: TextState) -> bool:
    """Без текста play нечего озвучивать."""
    return state.status != "empty"
