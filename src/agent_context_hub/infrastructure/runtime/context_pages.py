"""Position cursors and UTF-8 page boundaries for context tools."""

import base64
import json

from agent_context_hub.domain.message_routes import RouteError


def cursor_encode(value: dict[str, object]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()


def cursor_decode(value: str) -> dict[str, object]:
    if len(value) > 4096:
        raise RouteError("invalid_cursor")
    try:
        data = json.loads(base64.urlsafe_b64decode(value.encode()))
        if not isinstance(data, dict):
            raise ValueError("cursor")
        return {str(k): v for k, v in data.items()}
    except ValueError, TypeError, UnicodeError:
        raise RouteError("invalid_cursor") from None


def utf8_piece(data: bytes, offset: int, room: int, *, page_has_items: bool) -> str | None:
    """Return a whole-codepoint prefix, or defer the item to the next page."""
    if not 0 <= offset <= len(data) or (offset < len(data) and data[offset] & 0xC0 == 0x80):
        raise RouteError("invalid_cursor")
    stop = min(offset + room, len(data))
    while offset < stop < len(data) and data[stop] & 0xC0 == 0x80:
        stop -= 1
    if offset == stop and offset < len(data):
        if page_has_items:
            return None
        # data comes from a Python string encoded as strict UTF-8.
        first = data[offset]
        width = 2 if first < 0xE0 else 3 if first < 0xF0 else 4
        raise RouteError("page_too_small", minimum_bytes=width)
    return data[offset:stop].decode("utf-8")
