"""Свой текст (контракт (10)): синтез через TTS сервис (Synthesizer.speak) по предложениям в
фоновом потоке, проигрывание готовых подряд, удержание главного плеера на время звучания."""
import logging
import shutil
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from tts_player.dictation_gate import DictationGate  # noqa: E402
from tts_player.output_idle import OutputIdle  # noqa: E402
from tts_player.playback import Playback  # noqa: E402
from tts_player.player import Player  # noqa: E402
from tts_player.speech_text import split_sentences  # noqa: E402
from tts_player.synthesizer import Synthesizer  # noqa: E402
from tts_player.tts_client import TtsError  # noqa: E402

log = logging.getLogger("tts_player.text_speaker")

TextStatus = Literal["empty", "synthesizing", "playing", "paused", "stopped", "error"]
# свой текст звучит или вот-вот зазвучит: в этих статусах главный плеер в удержании, а стрелка
# назад и команда stop ставят текст на паузу
SOUNDING_STATUSES: tuple[TextStatus, ...] = ("playing", "synthesizing")
# поле подсвечивает звучащее предложение, пока текст звучит или стоит на паузе посреди
MARKED_STATUSES: tuple[TextStatus, ...] = ("playing", "paused")

Span = tuple[int, int]  # [начало, конец) в символах текста


@dataclass(frozen=True)
class TextState:
    """Снимок для экрана «Озвучка текста». empty — текста нет; synthesizing — play нажат, первое
    предложение ещё не готово; error — синтез или воспроизведение не удались, текст в error.
    sentence — предложение под позицией, [начало, конец) в символах текста; None — показывать
    нечего."""
    status: TextStatus
    position_s: float
    length_s: float  # сумма duration пришедших предложений
    error: str
    sentence: Span | None = None


@dataclass(frozen=True)
class _Ready:
    """Синтезированное предложение: файл, длительность и место в тексте из строки процесса."""
    path: Path
    duration: float
    span: Span


def text_sentences(text: str) -> list[tuple[str, Span]]:
    """Предложения своего текста и их места в нём: каждая непустая строка делится
    split_sentences отдельно (строка без точки в конце — отдельное предложение). Место ищется
    после конца предыдущего; не нашлось — пустой отрезок там, где кончилось прошлое."""
    sentences = []
    search_from = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        for sentence in split_sentences(line):
            start = text.find(sentence, search_from)
            if start < 0:
                sentences.append((sentence, (search_from, search_from)))
                continue
            search_from = start + len(sentence)
            sentences.append((sentence, (start, search_from)))
    return sentences


class _Synthesis:
    """Один синтез своего текста в фоновом потоке: предложения по порядку — speak, WAV —
    <out_dir>/<номер>.wav (сначала .part.wav, затем переименование); готовое — on_ready, всё
    готово — on_done, сбой — on_error(текст) и конец (неожиданная ошибка — ещё и строка в
    журнале), в главном цикле GLib. После stop колбэков
    нет; идущий запрос поток не ждёт (daemon), его ответ выбрасывается."""

    def __init__(self, sentences: list[tuple[str, Span]], out_dir: Path,
                 speak: Callable[[str], bytes], on_ready: Callable[["_Ready"], None],
                 on_done: Callable[[], None], on_error: Callable[[str], None]) -> None:
        self._sentences = sentences
        self._out_dir = out_dir
        self._speak = speak
        self._on_ready = on_ready
        self._on_done = on_done
        self._on_error = on_error
        self._stopped = threading.Event()
        threading.Thread(target=self._work, name="text-synthesis", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()

    def _work(self) -> None:
        for index, (text, span) in enumerate(self._sentences):
            if self._stopped.is_set():
                return
            path = self._out_dir / f"{index}.wav"
            try:
                duration = self._write(self._speak(text), path)
            except (TtsError, OSError, EOFError, wave.Error) as error:
                self._post(self._on_error, f"предложение {index}: {error}")
                return
            except Exception as error:  # noqa: BLE001 — неожиданное не оставляет текст в synthesizing
                log.exception("предложение %d своего текста: сбой синтеза", index)
                self._post(self._on_error, f"предложение {index}: {error}")
                return
            self._post(self._on_ready, _Ready(path, duration, span))
        self._post(self._on_done)

    @staticmethod
    def _write(data: bytes, path: Path) -> float:
        """WAV — в path через .part.wav; длительность, с. Недописанный файл не выглядит готовым."""
        partial = path.with_name(f"{path.stem}.part.wav")
        try:
            partial.write_bytes(data)
            with wave.open(str(partial), "rb") as wav:
                duration = wav.getnframes() / wav.getframerate()
            partial.replace(path)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return duration

    def _post(self, callback: Callable, *args) -> None:
        def call() -> bool:
            if not self._stopped.is_set():
                callback(*args)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(call)


class TextSpeaker:
    """Свой текст: синтез (_Synthesis, голосом главного плеера — player.voice) пишет предложения
    в <runtime>/tts-player/text/<n>/, готовые играют подряд своим Playback, пока остальные
    синтезируются.

    Удержание главного плеера решает одно место — _changed: статус synthesizing или
    playing — player.hold(), иначе player.release(). Паузу других плееров ведёт главный
    Player тем же MprisPause: в удержании он звучит для других (Player._speaking), поэтому
    своему тексту отдельного владельца паузы не нужно; ушедший в hold из playing главный
    плеер паузу не повторяет, а тишины перед звуком (gap_ms) у своего текста нет.

    Сбой синтеза (TTS сервис не ответил или ошибся, WAV не записан) — текст в error;
    звучащее готовое доигрывает, и статус error ставится, когда звучать нечему. Готовое
    после сбоя играет снова без нового синтеза; без готового play запускает синтез заново.

    Ворота диктовки (dictation, DictationGate, общие с главным Player): закрыты — _start
    звука не пускает, а запоминает предложение и позицию (_due); статус playing (или
    synthesizing до первого готового), поэтому главный плеер остаётся в удержании, как при
    звуке. Закрылись при звуке — звук стоп, запомнено начало того же предложения (файл —
    одно предложение). Открылись при статусе playing — запомненное звучит. ⏸ за закрытыми
    воротами — пауза на начале прерванного предложения, открытие её не снимает. После
    shutdown смена ворот ничего не делает.
    """

    def __init__(self, runtime_dir: Path, synthesizer: Synthesizer, player: Player,
                 audio_sink: str | None = None, output: OutputIdle | None = None,
                 dictation: DictationGate | None = None) -> None:
        """synthesizer — синтез через TTS сервис (speak; владелец — главный Player);
        dictation — ворота диктовки, None — без них; владелец — процесс, здесь только
        подписка."""
        self.on_change: Callable[[TextState], None] = lambda state: None
        self._text_root = Path(runtime_dir) / "tts-player" / "text"
        self._synthesizer = synthesizer
        self._player = player
        self._playback = Playback(audio_sink, output)
        self._playback.on_finished = self._on_finished
        self._playback.on_error = self._on_playback_error
        self._text = ""
        self._status: TextStatus = "empty"
        self._holding = False  # player.hold() вызван, release() ещё нет
        self._paused = False  # последнее, что ушло в player.keep_others()
        self._serial = 0  # номер последнего каталога <n>
        self._dir: Path | None = None
        self._run: _Synthesis | None = None
        self._sentences: list[_Ready] = []
        self._complete = False
        self._synth_failed = False
        self._error = ""
        # Без файла — курсор; с файлом — позиция, с которой запущен файл _index; с _due —
        # позиция, с которой зазвучит запомненное.
        self._position = 0.0
        self._index: int | None = None
        self._file_base = 0.0
        # Предложение, которому пора звучать, а ворота диктовки закрыты; позиция — _position
        self._due: int | None = None
        self._dictation = dictation
        self._shut = False  # после shutdown смена ворот диктовки ничего не делает
        if dictation is not None:
            dictation.subscribe(self._on_dictation)

    def state(self) -> TextState:
        now = self._now()
        return TextState(self._status, now, self._length(), self._error, self._sentence(now))

    def set_text(self, text: str) -> None:
        """Текст изменился: синтез отменён, звук стоп, каталог удалён; пустой — empty, иначе stopped."""
        if text == self._text:
            return
        self._text = text
        self._discard()
        self._status = self._rest_status()
        self._changed()

    def toggle_play_pause(self) -> None:
        """synthesizing/playing → paused (синтез идёт дальше); paused → с места; stopped и
        error — готовое с курсора (в конце — с начала), нет готового и синтеза — новый
        синтез; empty — ничего."""
        if self._status in SOUNDING_STATUSES:
            self._position = self._now()
            self._halt()
            self._status = "paused"
        elif self._status == "empty":
            return
        elif self._needs_synthesis():
            self._synthesize()
        else:
            position = self._position
            if self._over() and position >= self._length():
                position = 0.0
            if not self._synth_failed:
                self._error = ""
            self._play_from(position)
        self._changed()

    def seek(self, position_s: float) -> None:
        """Позиция в пределах уже синтезированного; статус не меняется."""
        position = min(max(position_s, 0.0), self._length())
        if self._status == "playing":
            self._halt()
            self._play_from(position)
        else:
            self._position = position
        self._changed()

    def shutdown(self) -> None:
        """Выход: синтез отменён, звук стоп, каталог удалён, главный плеер отпущен.

        Вызывается до Player.shutdown(): release() после него прошёл бы через Player._changed
        уже остановленного плеера — пауза других плееров (_follow_status: таймер продолжения
        _resume_later поверх уже остановленного MprisPause) и on_change окна."""
        self._shut = True
        self._discard()
        self._status = self._rest_status()
        self._holding = False
        self._player.release()

    def cleanup_leftovers(self) -> None:
        """При старте: удалить остатки прошлых запусков в <runtime>/tts-player/text/."""
        if not self._text_root.is_dir():
            return
        for entry in self._text_root.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)

    def _synthesize(self) -> None:
        """Новый синтез в новый каталог <n> голосом главного плеера; прежнее готовое сброшено."""
        self._discard()
        self._serial += 1
        while (self._text_root / str(self._serial)).exists():
            self._serial += 1
        out_dir = self._text_root / str(self._serial)
        try:
            out_dir.mkdir(parents=True)
        except OSError as error:
            self._fail(f"каталог синтеза не создан: {error}")
            return
        self._dir = out_dir
        voice = self._player.voice
        self._run = _Synthesis(text_sentences(self._text), out_dir,
                               lambda sentence: self._synthesizer.speak(sentence, voice),
                               self._on_ready, self._on_done, self._on_error)
        log.info("synthesis %s", out_dir)
        self._status = "synthesizing"

    def _on_ready(self, sentence: _Ready) -> None:
        self._sentences.append(sentence)
        if self._status in SOUNDING_STATUSES and self._index is None:
            self._play_from(self._position)
        self._changed()

    def _on_done(self) -> None:
        self._run = None
        self._complete = True
        if self._status in SOUNDING_STATUSES and self._index is None and self._due is None:
            self._run_out()
        self._changed()

    def _on_error(self, text: str) -> None:
        self._run = None
        self._fail(text)
        self._changed()

    def _fail(self, text: str) -> None:
        """Синтез не удался: текст в error; статус error, если звучать нечему."""
        if self._synth_failed:
            return
        log.info("synthesis failed: %s", text)
        self._synth_failed = True
        self._error = text
        sounding = self._index is not None or self._due is not None
        if not sounding and (self._status != "paused" or not self._sentences):
            self._status = "error"
            self._position = 0.0

    def _on_finished(self, path: Path) -> None:
        following = self._index + 1
        self._index = None
        if following < len(self._sentences):
            self._start(following, self._offset(following))
        else:
            self._run_out()
        self._changed()

    def _on_playback_error(self, path: Path, text: str, output_failed: bool) -> None:
        log.info("error %s: %s", path.name, text)
        self._position = self._file_base
        self._index = None
        self._status = "error"
        self._error = f"воспроизведение {path.name}: {text}"
        self._changed()

    def _play_from(self, position: float) -> None:
        """Файл, содержащий позицию; позиция за готовым — ждать следующее или конец."""
        for index in range(len(self._sentences)):
            offset = self._offset(index)
            if position < offset + self._sentences[index].duration:
                self._start(index, position)
                return
        self._position = position
        self._run_out()

    def _start(self, index: int, position: float) -> None:
        """Единственное место, где звучит Playback; за закрытыми воротами — только запомнить."""
        sentence = self._sentences[index]
        self._file_base = self._offset(index)
        self._position = position
        self._status = "playing"
        if self._dictating():
            self._index = None
            self._due = index
            return
        self._index = index
        self._due = None
        log.info("playing %s", sentence.path.name)
        self._playback.play(sentence.path, start_s=position - self._file_base)

    def _dictating(self) -> bool:
        """Ворота диктовки закрыты: звука сейчас нельзя."""
        return self._dictation is not None and self._dictation.closed()

    def _on_dictation(self) -> None:
        """Ворота диктовки сменились. Закрылись при synthesizing или playing — пауза, как ⏸, на
        начале прерванного предложения (синтез идёт дальше): открытие её не снимает, продолжает
        ▶. Открылись при playing с запомненным (▶ за закрытыми воротами) — оно звучит."""
        if self._shut:
            return
        if self._dictating() and self._status in SOUNDING_STATUSES:
            index = self._index if self._index is not None else self._due
            position = self._offset(index) if index is not None else self._now()
            self._halt()
            self._position = position
            self._status = "paused"
        elif not self._dictating() and self._status == "playing" and self._due is not None:
            self._start(self._due, self._position)
        self._changed()

    def _run_out(self) -> None:
        """Готовое кончилось: синтез завершён — stopped с начала, не удался — error с начала,
        идёт — ждать следующее (synthesizing без готового, иначе playing)."""
        if self._complete:
            self._status = "stopped"
            self._position = 0.0
        elif self._synth_failed:
            self._status = "error"
            self._position = 0.0
        else:
            self._status = "playing" if self._sentences else "synthesizing"
            self._position = self._length()

    def _halt(self) -> None:
        self._playback.stop()
        self._index = None
        self._due = None

    def _stop_run(self) -> None:
        if self._run is not None:
            self._run.stop()
            self._run = None

    def _discard(self) -> None:
        """Звук стоп, процесс остановлен, каталог удалён, готовое и ошибка сброшены."""
        self._halt()
        self._stop_run()
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
        self._sentences = []
        self._complete = False
        self._synth_failed = False
        self._error = ""
        self._position = 0.0

    def _needs_synthesis(self) -> bool:
        """Для текущего текста нет готового звука и не будет: синтеза нет или он не удался."""
        if self._sentences or self._complete:
            return False
        return self._run is None or self._synth_failed

    def _over(self) -> bool:
        """Синтез больше ничего не пришлёт."""
        return self._complete or self._synth_failed

    def _rest_status(self) -> TextStatus:
        return "stopped" if self._text.strip() else "empty"

    def _offset(self, index: int) -> float:
        return sum(s.duration for s in self._sentences[:index])

    def _length(self) -> float:
        return sum(s.duration for s in self._sentences)

    def _sentence(self, now: float) -> Span | None:
        """Место в тексте предложения, которое звучит в момент now."""
        if self._status not in MARKED_STATUSES:
            return None
        offset = 0.0
        for sentence in self._sentences:
            if now < offset + sentence.duration:
                return sentence.span
            offset += sentence.duration
        return None

    def _now(self) -> float:
        if self._index is None:
            return self._position
        at = self._playback.position()
        return self._position if at is None else self._file_base + at

    def _changed(self) -> None:
        """Каждая смена статуса доходит сюда: сначала удержание главного плеера, затем экран.
        keep_others(True) — до release, keep_others(False) — после hold: на ⏸ и ▶ своего текста
        главный плеер для других не замолкает ни на миг — иначе release без keep_others
        запустил бы продолжение, а следующий keep_others — новую паузу других."""
        paused = self._status == "paused"
        if paused and not self._paused:
            self._paused = True
            self._player.keep_others(True)
        holding = self._status in SOUNDING_STATUSES
        if holding != self._holding:
            self._holding = holding
            if holding:
                self._player.hold()
            else:
                self._player.release()
        if not paused and self._paused:
            self._paused = False
            self._player.keep_others(False)
        try:
            self.on_change(self.state())
        except Exception:
            log.exception("on_change: ошибка обработчика экрана")
