"""Same-handle, bounded Claude caller ancestry reads; never changes source rules."""

import hashlib
import json
import os
from typing import BinaryIO

from agent_context_hub.adapters.message_rounds import (
    CallerWindowIncomplete,
    Record,
    claude_caller,
)
from agent_context_hub.domain.message_routes import CallerOrigin, RouteError, RouteSession

from .json_fields import JsonFields
from .route_sources import MAX_RECORD, source_path

MAX_WINDOW = 64 * 1024 * 1024
MAX_ROWS = 4096
CACHE_TYPES = frozenset({"api-request-blob", "api-request"})


def cache_record(raw: bytes) -> bool:
    # A complete, syntax-checked cache record without ancestry IDs cannot be a
    # prompt or a linked tool call. Nested type strings never establish this type.
    root = JsonFields(raw.decode("utf-8")).root
    return (
        root.get("type") in CACHE_TYPES
        and root.child("uuid") is None and root.child("parentUuid") is None
        and root.child("origin") is None
    )


def verify_span(stream: BinaryIO, start: int, end: int, expected: str) -> None:
    stream.seek(start)
    left, digest = end - start, hashlib.sha256()
    while left:
        raw = stream.read(min(left, 1024 * 1024))
        if not raw:
            raise RouteError("source_generation_changed")
        digest.update(raw)
        left -= len(raw)
    if digest.hexdigest() != expected:
        raise RouteError("source_generation_changed")


def window(stream: BinaryIO, end: int, width: int) -> tuple[tuple[Record, ...], int, str]:
    begin = max(0, end - width)
    stream.seek(max(0, begin - 1))
    boundary = not begin or stream.read(1) == b"\n"
    stream.seek(begin)
    if not boundary:
        # At most this fixed window; an incomplete first line has no ancestry authority.
        stream.readline(end - stream.tell())
    start = stream.tell()
    digest = hashlib.sha256()
    result: list[Record] = []
    while stream.tell() < end:
        offset = stream.tell()
        raw = stream.readline(end - offset)
        if not raw:
            raise RouteError("source_generation_changed")
        digest.update(raw)
        if not raw.endswith(b"\n"):
            break
        try:
            if len(raw) > MAX_RECORD:
                if cache_record(raw):
                    continue
                raise RouteError("native_record_limit")
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ValueError("record")
            if (
                isinstance(row.get("type"), str) and row["type"] in CACHE_TYPES
                and not {"uuid", "parentUuid", "origin"}.intersection(row)
            ):
                continue
        except (ValueError, TypeError, RecursionError):
            raise RouteError("schema_mismatch") from None
        if len(result) >= MAX_ROWS:
            raise RouteError("observation_limit")
        result.append((row, {"start":offset, "end":stream.tell(),
                             "sha256":hashlib.sha256(raw).hexdigest()}))
    return tuple(result), start, digest.hexdigest()


def resolve_claude_origin(
    session: RouteSession, tool: str, arguments: dict[str, object]
) -> CallerOrigin:
    if session.endpoint != "claude":
        raise RouteError("source_unverified")
    path = source_path(session)
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        end, width = stat.st_size, MAX_RECORD
        previous: tuple[int, str] | None = None
        while True:
            if path.stat().st_ino != stat.st_ino or os.fstat(stream.fileno()).st_size < end:
                raise RouteError("source_generation_changed")
            if previous is not None:
                verify_span(stream, previous[0], end, previous[1])
            rows, start, digest = window(stream, end, width)
            try:
                result = claude_caller(session, rows, tool, arguments)
            except CallerWindowIncomplete:
                if start == 0:
                    raise RouteError("caller_context_unverified") from None
                if width >= MAX_WINDOW:
                    raise RouteError("observation_limit") from None
                previous = start, digest
                width = min(width * 2, MAX_WINDOW)
                continue
            verify_span(stream, start, end, digest)
            current = os.fstat(stream.fileno())
            if path.stat().st_ino != stat.st_ino or current.st_size < end:
                raise RouteError("source_generation_changed")
            return result
