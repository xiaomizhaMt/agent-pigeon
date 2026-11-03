"""Recognize literal native method tables without evaluating client JavaScript."""

import re
from collections.abc import Iterator

from agent_context_hub.domain.message_routes import RouteError

from .codex_host_protocol import VERSIONS

METHODS = {name: value for name, value in VERSIONS.items() if name != "initialize"}
TOKENS = re.compile(
    r"(?P<space>\s+)|(?P<comment>//[^\r\n]*|/\*[\s\S]*?\*/)"
    r"|(?P<string>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"
    r"|(?P<word>[A-Za-z_$][A-Za-z0-9_$]*)|(?P<number>[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
    r"|(?P<other>.)",
    re.DOTALL,
)

REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\r\n])+/[a-z]*")


def tokens(source: str) -> Iterator[tuple[str | None, str]]:
    position, previous = 0, ""
    while position < len(source):
        match = TOKENS.match(source, position)
        if match is None:
            raise RouteError("native_method_table_unrecognized")
        kind, value = match.lastgroup, match.group()
        if value == "/" and previous in (
            "",
            "=",
            "(",
            "[",
            ":",
            ",",
            "!",
            "?",
            "|",
            "&",
            ">",
            "return",
            "case",
        ):
            literal = REGEX.match(source, position)
            if literal:
                position, previous = literal.end(), "regex"
                yield "regex", literal.group()
                continue
        position = match.end()
        if kind in ("space", "comment"):
            continue
        previous = value
        yield kind, value


def native_method_table(sources: tuple[str, ...]) -> dict[str, int]:
    candidates: list[dict[str, int]] = []
    for source in sources:
        if len(source) > 16 * 1024 * 1024:
            raise RouteError("native_method_table_unrecognized")
        table: dict[str, int] | None = None
        previous, key, phase, duplicate = "", "", 0, False
        for kind, value in tokens(source):
            if value == "{" and previous in ("=", "(", ":", ","):
                table, phase, duplicate = {}, 0, False
                previous = value
                continue
            if table is not None and value == "}" and phase in (0, 3):
                if METHODS.keys() <= table.keys():
                    if duplicate:
                        raise RouteError("native_method_table_conflict")
                    candidates.append({name: table[name] for name in METHODS})
                    if len(candidates) > 64:
                        raise RouteError("native_method_table_unrecognized")
                table = None
            elif table is not None and phase == 0:
                key = value
                if kind == "string":
                    key = key[1:-1]
                    if "\\" in key or "${" in key:
                        table = None
                elif kind != "word":
                    table = None
                if len(key) > 256:
                    table = None
                phase = 1
            elif table is not None and phase == 1:
                if value != ":":
                    table = None
                phase = 2
            elif table is not None and phase == 2:
                if (
                    kind != "number"
                    or not value.isascii()
                    or not value.isdigit()
                    or len(value) > 9
                    or len(table) >= 512
                ):
                    table = None
                else:
                    duplicate = duplicate or key in table
                    table[key] = int(value)
                phase = 3
            elif table is not None and phase == 3:
                if value != ",":
                    table = None
                phase = 0
            previous = value
    if not candidates:
        raise RouteError("native_method_table_unrecognized")
    if any(value != candidates[0] for value in candidates):
        raise RouteError("native_method_table_conflict")
    if candidates[0] != METHODS:
        raise RouteError("native_method_versions_unsupported")
    return candidates[0]
