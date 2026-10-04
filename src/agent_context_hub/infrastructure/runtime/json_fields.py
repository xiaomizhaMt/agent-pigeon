"""Validate JSON while decoding only requested field values.

Client settings can contain prompts and credentials beside project metadata.
Unselected strings are scanned for JSON syntax, never decoded as values or logged.
"""

import json
import re
from dataclasses import dataclass

_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_HEX = frozenset("0123456789abcdefABCDEF")


class JsonFields:
    def __init__(self, text: str) -> None:
        self.text = text
        self.start = self._ws(0)
        self.end = self._end(self.start, 0)
        if self._ws(self.end) != len(text):
            raise ValueError("metadata_json")

    def _ws(self, pos: int) -> int:
        while pos < len(self.text) and self.text[pos] in " \r\n\t":
            pos += 1
        return pos

    def _string_end(self, pos: int) -> int:
        text = self.text
        if pos >= len(text) or text[pos] != '"':
            raise ValueError("metadata_json")
        pos += 1
        while pos < len(text):
            ch = text[pos]
            if ch == '"':
                return pos + 1
            if ord(ch) < 32:
                raise ValueError("metadata_json")
            if ch == "\\":
                pos += 1
                if pos >= len(text):
                    break
                if text[pos] == "u":
                    digits = text[pos + 1 : pos + 5]
                    if len(digits) != 4 or any(c not in _HEX for c in digits):
                        raise ValueError("metadata_json")
                    pos += 4
                elif text[pos] not in '"\\/bfnrt':
                    raise ValueError("metadata_json")
            pos += 1
        raise ValueError("metadata_json")

    def _end(self, pos: int, depth: int) -> int:
        text = self.text
        if depth > 64 or pos >= len(text):
            raise ValueError("metadata_json")
        ch = text[pos]
        if ch == '"':
            return self._string_end(pos)
        if ch in "[{":
            close = "]" if ch == "[" else "}"
            pos = self._ws(pos + 1)
            if pos < len(text) and text[pos] == close:
                return pos + 1
            keys: set[str] = set()
            while True:
                if ch == "{":
                    end = self._string_end(pos)
                    key = json.loads(text[pos:end])
                    if key in keys:
                        raise ValueError("duplicate_metadata_key")
                    keys.add(key)
                    pos = self._ws(end)
                    if pos >= len(text) or text[pos] != ":":
                        raise ValueError("metadata_json")
                    pos = self._ws(pos + 1)
                pos = self._ws(self._end(pos, depth + 1))
                if pos < len(text) and text[pos] == close:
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
        doc, text = self.document, self.document.text
        if text[self.start] != "{":
            raise ValueError("metadata_object")
        pos = doc._ws(self.start + 1)
        while text[pos] != "}":
            end = doc._string_end(pos)
            name = json.loads(text[pos:end])
            begin = doc._ws(doc._ws(end) + 1)
            end = doc._end(begin, 0)
            if name == key:
                return JsonField(doc, begin, end)
            pos = doc._ws(end)
            if text[pos] == "}":
                break
            pos = doc._ws(pos + 1)
        return None

    def value(self) -> object:
        return json.loads(self.document.text[self.start : self.end])

    def get(self, key: str) -> object:
        value = self.child(key)
        return None if value is None else value.value()

    def keys(self, limit: int = 10000) -> tuple[str, ...]:
        """Names only; used for an explicitly selected client membership map."""
        doc, text = self.document, self.document.text
        if text[self.start] != "{":
            raise ValueError("metadata_object")
        result: list[str] = []
        pos = doc._ws(self.start + 1)
        while text[pos] != "}":
            if len(result) >= limit:
                raise ValueError("metadata_limit")
            end = doc._string_end(pos)
            result.append(json.loads(text[pos:end]))
            begin = doc._ws(doc._ws(end) + 1)
            pos = doc._ws(doc._end(begin, 0))
            if text[pos] == "}":
                break
            pos = doc._ws(pos + 1)
        return tuple(result)

    def items(self, limit: int = 10000) -> tuple[JsonField, ...]:
        doc, text = self.document, self.document.text
        if text[self.start] != "[":
            raise ValueError("metadata_array")
        result: list[JsonField] = []
        pos = doc._ws(self.start + 1)
        while text[pos] != "]":
            if len(result) >= limit:
                raise ValueError("metadata_limit")
            end = doc._end(pos, 0)
            result.append(JsonField(doc, pos, end))
            pos = doc._ws(end)
            if text[pos] == "]":
                break
            pos = doc._ws(pos + 1)
        return tuple(result)
