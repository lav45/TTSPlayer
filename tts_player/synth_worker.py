"""Процесс синтеза «Озвучки текста»: режет текст на предложения и пишет WAV по одному.

Предложение кончается точкой (split_sentences claude_code_tts) или переносом строки: строка
без точки в конце — отдельное предложение, пустые строки пропускаются.

Запускается интерпретатором claude-tts: `<python> -P synth_worker.py <out_dir>` (-P: каталог
скрипта не в sys.path). Процесс — лидер своей группы: плеер гасит группу целиком.
Текст читается из stdin целиком, UTF-8. В stdout идут строки JSON в UTF-8 (каждая сразу
сбрасывается):
{"count": k}, затем {"index": i, "path": ..., "duration": ..., "start": ..., "end": ...} по
порядку (start/end — смещения предложения в символах присланного текста, для подсветки
звучащего места), затем {"done": true}; при сбое синтеза предложения — {"error": ...} и выход с кодом 1.
Выход 2 — не удалось импортировать claude_code_tts. Импортирует только stdlib и
claude_code_tts: tts_player в окружении claude-tts недоступен.
"""
import json
import os
import sys
import wave
from pathlib import Path

EXIT_OK = 0
EXIT_SYNTH_FAILED = 1
EXIT_IMPORT_FAILED = 2
DEFAULT_PERSONA = "claude-prime"  # как у daemon и bridge, когда в конфиге персоны нет


PROTOCOL_STREAM = sys.stdout  # main() заменяет его копией fd 1, пока fd 1 не ушёл в stderr


def emit(message: dict) -> None:
    """Печатает одну строку JSON в поток протокола и сразу сбрасывает буфер."""
    PROTOCOL_STREAM.write(json.dumps(message, ensure_ascii=False) + "\n")
    PROTOCOL_STREAM.flush()


def wav_duration(path: Path) -> float:
    """Длительность WAV в секундах."""
    with wave.open(str(path), "rb") as wav:
        return wav.getnframes() / wav.getframerate()


def synthesize(sentence: str, persona: str, path: Path, synthesize_speech) -> float:
    """Пишет предложение в `<i>.part.wav`, переименовывает в path после успеха; возвращает длительность.

    Недописанный файл (убитый процесс) остаётся под именем .part.wav и не выглядит готовым.
    """
    partial = path.with_name(f"{path.stem}.part.wav")
    try:
        if not synthesize_speech(sentence, persona, partial):
            raise RuntimeError("синтез не удался")
        duration = wav_duration(partial)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return duration


def split_text(text: str, split_sentences) -> list[str]:
    """Предложения текста: каждая непустая строка делится split_sentences отдельно."""
    sentences = []
    for line in text.splitlines():
        if line.strip():
            sentences.extend(split_sentences(line))
    return sentences


def sentence_spans(text: str, sentences: list[str]) -> list[tuple[int, int]]:
    """Смещения предложений в тексте: каждое ищется после конца предыдущего, как в
    claude_code_tts.bridge.build_marks; не нашлось — пустой отрезок там, где кончилось прошлое."""
    spans = []
    search_from = 0
    for sentence in sentences:
        start = text.find(sentence, search_from)
        if start < 0:
            spans.append((search_from, search_from))
            continue
        search_from = start + len(sentence)
        spans.append((start, search_from))
    return spans


def protect_protocol() -> None:
    """Протокол — в копию fd 1; сам fd 1 и sys.stdout — в stderr.

    Посторонний вывод claude_code_tts (print) и его дочерних процессов, унаследовавших fd 1,
    уходит в stderr и протокол не портит.
    """
    global PROTOCOL_STREAM
    sys.stdout.flush()
    protocol_fd = os.dup(1)
    PROTOCOL_STREAM = os.fdopen(protocol_fd, "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr


def main(argv: list[str]) -> int:
    """Синтезирует предложения текста из stdin в WAV-файлы каталога argv[1]."""
    os.setpgid(0, 0)  # лидер своей группы: плеер гасит воркера вместе с sherpa/piper/ffmpeg
    protect_protocol()
    out_dir = Path(argv[1])
    try:
        from claude_code_tts.bridge import split_sentences
        from claude_code_tts.config import load_raw_config
        from claude_code_tts.daemon import daemon_generate_speech
    except Exception as error:
        emit({"error": f"import claude_code_tts: {error!r}"})
        return EXIT_IMPORT_FAILED

    text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    sentences = split_text(text, split_sentences)
    emit({"count": len(sentences)})
    if sentences:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            persona = load_raw_config().get("active_persona", DEFAULT_PERSONA)
        except Exception as error:
            emit({"error": f"голос не определён: {error!r}"})
            return EXIT_SYNTH_FAILED
        if not isinstance(persona, str) or not persona:
            emit({"error": "голос не определён: active_persona пуст или не строка"})
            return EXIT_SYNTH_FAILED
        spans = sentence_spans(text, sentences)
        for index, sentence in enumerate(sentences):
            path = out_dir / f"{index}.wav"
            try:
                duration = synthesize(sentence, persona, path, daemon_generate_speech)
            except Exception as error:
                emit({"error": f"предложение {index}: {error}"})
                return EXIT_SYNTH_FAILED
            start, end = spans[index]
            emit({"index": index, "path": str(path), "duration": duration,
                  "start": start, "end": end})
    emit({"done": True})
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv))
