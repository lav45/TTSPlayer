"""Разбор ответа сервера К2–К6 и сервиса К5, общий для клиентов server_api и tts_client: поле
ответа с проверкой типа и текст причины ответа не 2xx (рядом — их адрес, server_address)."""
import json

ERROR_TEXT_LIMIT = 200  # сколько знаков тела ответа не 2xx попадает в причину, если в нём нет поля error


def field(item, name: str, hint):
    """Поле name объекта item; нет его или тип не hint — KeyError или TypeError. Число — не bool."""
    value = item[name]
    if not isinstance(value, hint) or (isinstance(value, bool) and hint is not bool):
        raise TypeError(f"{name}: {value!r} не {hint}")
    return value


def error_text(body: bytes) -> str:
    """Поле error ответа ({"error": "…"}), иначе начало тела как есть."""
    text = body.decode("utf-8", errors="replace")
    try:
        fields = json.loads(text)
    except ValueError:
        return text[:ERROR_TEXT_LIMIT]
    if isinstance(fields, dict) and isinstance(fields.get("error"), str):
        return fields["error"]
    return text[:ERROR_TEXT_LIMIT]
