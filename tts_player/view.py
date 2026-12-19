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
    """Первые TITLE_WORDS слов озвученного текста одной строкой; сервер текста не отдал — NO_TEXT;
    без текста — проект."""
    if message.no_text:
        return NO_TEXT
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


def tree_rows(state: PlayerState) -> list[SessionRow | MessageRow]:
    """Папки сессий по порядку списка; дорожки — сразу за заголовком открытой."""
    tree: list[SessionRow | MessageRow] = []
    for folder in session_rows(state):
        tree.append(folder)
        if folder.open:
            tree += rows(state)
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
