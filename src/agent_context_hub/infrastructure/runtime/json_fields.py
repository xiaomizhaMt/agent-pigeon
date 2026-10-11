"""Validate JSON while decoding only requested field values.

Client settings can contain prompts and credentials beside project metadata.
Unselected strings are scanned for JSON syntax, never decoded as values or logged.
"""

import json
import re
from dataclasses import dataclass

_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+"')
_SPACE = re.compile(r"[ \r\n\t]*")
MAX_INDEX_ENTRIES = 100_000


class JsonFields:
    def __init__(self, text: str) -> None:
        self.text = text
        self.objects: dict[int, dict[str, tuple[int, int]]] = {}
        self.arrays: dict[int, tuple[tuple[int, int], ...]] = {}
        self._entries = 0
        self.start = self._ws(0)
        self.end = self._end(self.start, 0)
        if self._ws(self.end) != len(text):
            raise ValueError("metadata_json")

    def _ws(self, pos: int) -> int:
        match = _SPACE.match(self.text, pos)
        assert match is not None
        return match.end()

    def _string_end(self, pos: int) -> int:
        match = _STRING.match(self.text, pos)
        if match is None:
            raise ValueError("metadata_json")
        return match.end()

    def _entry(self) -> None:
        self._entries += 1
        if self._entries > MAX_INDEX_ENTRIES:
            raise ValueError("metadata_limit")

    def _end(self, pos: int, depth: int) -> int:
        text = self.text
        if depth > 64 or pos >= len(text):
            raise ValueError("metadata_json")
        ch = text[pos]
        if ch == '"':
            return self._string_end(pos)
        if ch in "[{":
            start = pos
            close = "]" if ch == "[" else "}"
            fields: dict[str, tuple[int, int]] = {}
            items: list[tuple[int, int]] = []
            if ch == "{":
                self.objects[start] = fields
            pos = self._ws(pos + 1)
            if pos < len(text) and text[pos] == close:
                if ch == "[":
                    self.arrays[start] = ()
                return pos + 1
            while True:
                self._entry()
                if ch == "{":
                    end = self._string_end(pos)
                    key = json.loads(text[pos:end])
                    if key in fields:
                        raise ValueError("duplicate_metadata_key")
                    pos = self._ws(end)
                    if pos >= len(text) or text[pos] != ":":
                        raise ValueError("metadata_json")
                    pos = self._ws(pos + 1)
                begin = pos
                end = self._end(begin, depth + 1)
                if ch == "{":
                    fields[key] = (begin, end)
                else:
                    items.append((begin, end))
                pos = self._ws(end)
                if pos < len(text) and text[pos] == close:
                    if ch == "[":
                        self.arrays[start] = tuple(items)
                    return pos + 1
                if pos >= len(text) or text[pos] != ",":
                    raise ValueError("metadata_json")
                pos = self._ws(pos + 1)
        for literal in ("null", "true", "false"):
            if text.startswith(literal, pos):
                return pos + len(literal)
        match = _NUMBER.match(text, pos)
        if match is not None:
            return match.end()
        raise ValueError("metadata_json")

    @property
    def root(self) -> JsonField:
        return JsonField(self, self.start, self.end)


@dataclass(frozen=True)
class JsonField:
    document: JsonFields
    start: int
    end: int

    def child(self, key: str) -> JsonField | None:
        fields = self.document.objects.get(self.start)
        if fields is None:
            raise ValueError("metadata_object")
        span = fields.get(key)
        return JsonField(self.document, *span) if span is not None else None

    def value(self) -> object:
        return json.loads(self.document.text[self.start : self.end])

    def get(self, key: str) -> object:
        value = self.child(key)
        return None if value is None else value.value()

    def keys(self, limit: int = 10000) -> tuple[str, ...]:
        """Names only; used for an explicitly selected client membership map."""
        fields = self.document.objects.get(self.start)
        if fields is None:
            raise ValueError("metadata_object")
        if len(fields) > limit:
            raise ValueError("metadata_limit")
        return tuple(fields)

    def items(self, limit: int = 10000) -> tuple[JsonField, ...]:
        items = self.document.arrays.get(self.start)
        if items is None:
            raise ValueError("metadata_array")
        if len(items) > limit:
            raise ValueError("metadata_limit")
        return tuple(JsonField(self.document, *span) for span in items)
