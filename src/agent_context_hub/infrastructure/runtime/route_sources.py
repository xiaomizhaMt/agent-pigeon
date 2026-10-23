"""Read only the log resolved from native session metadata, with bounded evidence."""

import asyncio
import json
import time
from pathlib import Path
from typing import cast

from agent_context_hub.adapters.message_rounds import (
    Record,
    claude_caller,
    claude_prompt,
    codex_caller,
    obj,
)
from agent_context_hub.adapters.route_envelope import digest
from agent_context_hub.domain.message_routes import CallerOrigin, RouteError, RouteSession
from agent_context_hub.infrastructure.runtime.source_files import native_read_path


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


def records(session: RouteSession, value: dict[str, object] | None = None) -> tuple[Record, ...]:
    path = source_path(session)
    stat = path.stat()
    offset = 0
    with path.open("rb") as stream:
        if value is None:
            # Only caller/progress lookups use a tail; delivery observations use an anchor.
            offset = max(0, stat.st_size - 2 * 1024 * 1024)
            stream.seek(offset)
            if offset:
                stream.readline(2 * 1024 * 1024)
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
            stream.seek(read_from)
            prefix = stream.read(size - read_from)
            if value.get("window_sha256") is not None and digest(prefix) != value["window_sha256"]:
                raise RouteError("source_generation_changed")
            stream.seek(read_from)
            offset = read_from
        raw = stream.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise RouteError("observation_limit")
    result: list[Record] = []
    for line in raw.splitlines(keepends=True):
        if len(result) >= 4096:
            raise RouteError("observation_limit")
        if not line.endswith(b"\n"):
            break
        if len(line) > 2 * 1024 * 1024:
            raise RouteError("native_record_limit")
        try:
            value_json = json.loads(line)
            if not isinstance(value_json, dict):
                raise ValueError("record")
            row: dict[str, object] = {str(k): v for k, v in value_json.items()}
        except ValueError, TypeError, RecursionError:
            raise RouteError("schema_mismatch") from None
        result.append((row, {"start": offset, "end": offset + len(line), "sha256": digest(line)}))
        offset += len(line)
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
            data = await asyncio.to_thread(records, session)
            if session.endpoint == "codex":
                if not turn_id:
                    raise RouteError("caller_identity_unverified")
                return codex_caller(session, turn_id, data)
            return claude_caller(session, data, tool, arguments)
        except RouteError as error:
            if error.code != "caller_context_unverified" or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(min(0.025, max(0, deadline - time.monotonic())))


def evidence_window(session: RouteSession, rows: tuple[Record, ...]) -> bytes:
    if not rows:
        raise RouteError("native_evidence_unavailable")
    start, end = cast(int, rows[0][1]["start"]), cast(int, rows[-1][1]["end"])
    if not 0 <= start < end or end - start > 16 * 1024 * 1024:
        raise RouteError("observation_limit")
    with source_path(session).open("rb") as stream:
        stream.seek(start)
        raw = stream.read(end - start)
    for _, proof in rows:
        a, b = cast(int, proof["start"]) - start, cast(int, proof["end"]) - start
        if digest(raw[a:b]) != proof["sha256"]:
            raise RouteError("source_generation_changed")
    return raw
