"""Read only the log resolved from native session metadata, with bounded evidence."""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import cast

from agent_context_hub.adapters.message_rounds import (
    Record,
    claude_prompt,
    codex_caller,
    obj,
)
from agent_context_hub.adapters.route_envelope import digest
from agent_context_hub.domain.message_routes import CallerOrigin, RouteError, RouteSession
from agent_context_hub.infrastructure.runtime.source_files import native_read_path

CODEX_WINDOW = 64 * 1024 * 1024
OTHER_WINDOW = 16 * 1024 * 1024
MAX_RECORD = 2 * 1024 * 1024


def window_limit(session: RouteSession) -> int:
    return CODEX_WINDOW if session.endpoint == "codex" else OTHER_WINDOW


def source_path(session: RouteSession) -> Path:
    path = native_read_path(Path(session.source_path))
    if (
        not path.is_absolute()
        or path.suffix != ".jsonl"
        or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))
    ):
        raise RouteError("source_unverified")
    return path


def anchor(session: RouteSession) -> dict[str, object]:
    path = source_path(session)
    stat = path.stat()
    with path.open("rb") as stream:
        stream.seek(max(0, stat.st_size - 2048))
        tail = stream.read(2048)
    previous = records(session)
    roots = [
        cast(int, e["start"])
        for r, e in previous
        if (
            claude_prompt(r)
            if session.endpoint == "claude"
            else obj(r.get("payload")).get("type") == "task_started"
        )
    ]
    read_from = roots[-1] if roots else stat.st_size
    if not 0 <= read_from <= stat.st_size:
        raise RouteError("source_unstable")
    if stat.st_size - read_from > window_limit(session):
        raise RouteError("observation_limit")
    with path.open("rb") as stream:
        stream.seek(read_from)
        prefix = stream.read(stat.st_size - read_from)
    return {
        "session_id": session.session_id,
        "generation": session.generation,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "tail_sha256": digest(tail),
        "read_from": read_from,
        "window_sha256": digest(prefix),
    }


def records(
    session: RouteSession, value: dict[str, object] | None = None, *, full_codex: bool = False
) -> tuple[Record, ...]:
    path = source_path(session)
    offset = 0
    result: list[Record] = []
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        if value is None:
            # Tail is the fast path. A missing Codex start requires the bounded full source.
            if full_codex and session.endpoint != "codex":
                raise RouteError("source_unverified")
            offset = 0 if full_codex else max(0, stat.st_size - MAX_RECORD)
            stream.seek(offset)
            if offset:
                stream.readline(MAX_RECORD)
                offset = stream.tell()
        else:
            size = value.get("size")
            if (
                type(size) is not int
                or value.get("inode") != stat.st_ino
                or value.get("session_id") != session.session_id
                or value.get("generation") != session.generation
                or not 0 <= size <= stat.st_size
            ):
                raise RouteError("source_generation_changed")
            assert isinstance(size, int)
            if stat.st_size - size > 16 * 1024 * 1024:
                raise RouteError("observation_limit")
            stream.seek(max(0, size - 2048))
            if digest(stream.read(min(size, 2048))) != value.get("tail_sha256"):
                raise RouteError("source_generation_changed")
            read_from = value.get("read_from", size)
            if type(read_from) is not int or not 0 <= read_from <= size:
                raise RouteError("source_generation_changed")
            if stat.st_size - read_from > window_limit(session):
                raise RouteError("observation_limit")
            stream.seek(read_from)
            prefix = stream.read(size - read_from)
            if value.get("window_sha256") is not None and digest(prefix) != value["window_sha256"]:
                raise RouteError("source_generation_changed")
            stream.seek(read_from)
            offset = read_from
        if stat.st_size - offset > window_limit(session):
            raise RouteError("observation_limit")
        while offset < stat.st_size:
            if len(result) >= 4096:
                raise RouteError("observation_limit")
            line = stream.readline(min(MAX_RECORD + 1, stat.st_size - offset))
            if len(line) > MAX_RECORD:
                if session.endpoint != "codex":
                    raise RouteError("native_record_limit")
                # Never skip an ordinary message, only recognized top-level native state.
                from .human_source import skip_snapshot

                try:
                    skipped = skip_snapshot(stream, line, stat.st_size - offset)
                except RouteError:
                    raise RouteError("native_record_limit") from None
                if skipped is None:
                    break
                offset += skipped
                continue
            if not line.endswith(b"\n"):
                break
            try:
                value_json = json.loads(line)
                if not isinstance(value_json, dict):
                    raise ValueError("record")
                row: dict[str, object] = {str(k): v for k, v in value_json.items()}
            except ValueError, TypeError, RecursionError:
                raise RouteError("schema_mismatch") from None
            proof = {"start": offset, "end": offset + len(line), "sha256": digest(line)}
            result.append((row, proof))
            offset += len(line)
        if path.stat().st_ino != stat.st_ino or os.fstat(stream.fileno()).st_size < stat.st_size:
            raise RouteError("source_generation_changed")
    if session.endpoint == "codex" and value is None and not full_codex and not any(
        obj(row.get("payload")).get("type") == "task_started" for row, _ in result
    ):
        return records(session, full_codex=True)
    return tuple(result)


async def resolve_caller(
    session: RouteSession,
    turn_id: str | None,
    tool: str,
    arguments: dict[str, object],
) -> CallerOrigin:
    deadline = time.monotonic() + 1
    while True:
        try:
            if session.endpoint == "claude":
                from .claude_origin_source import resolve_claude_origin

                return await asyncio.to_thread(resolve_claude_origin, session, tool, arguments)
            data = await asyncio.to_thread(records, session)
            if session.endpoint == "codex":
                if not turn_id:
                    raise RouteError("caller_identity_unverified")
                if not any(
                    obj(row.get("payload")).get("type") == "task_started"
                    and obj(row.get("payload")).get("turn_id") == turn_id
                    for row, _ in data
                ):
                    data = await asyncio.to_thread(records, session, full_codex=True)
                return codex_caller(session, turn_id, data)
            raise RouteError("caller_identity_unverified")
        except RouteError as error:
            if error.code != "caller_context_unverified" or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(min(0.025, max(0, deadline - time.monotonic())))


def evidence_window(session: RouteSession, rows: tuple[Record, ...]) -> bytes:
    if not rows:
        raise RouteError("native_evidence_unavailable")
    start, end = cast(int, rows[0][1]["start"]), cast(int, rows[-1][1]["end"])
    if not 0 <= start < end or end - start > window_limit(session):
        raise RouteError("observation_limit")
    with source_path(session).open("rb") as stream:
        stream.seek(start)
        raw = stream.read(end - start)
    for _, proof in rows:
        a, b = cast(int, proof["start"]) - start, cast(int, proof["end"]) - start
        if digest(raw[a:b]) != proof["sha256"]:
            raise RouteError("source_generation_changed")
    return raw
