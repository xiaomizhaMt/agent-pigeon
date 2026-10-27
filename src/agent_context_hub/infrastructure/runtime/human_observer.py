"""Incremental, read-only human input scanning of known chain members only."""

import asyncio
import copy
import hashlib
import json
import time
from dataclasses import asdict
from typing import cast

from agent_context_hub.adapters.human_messages import human_event
from agent_context_hub.application.message_route_ports import RouteDirectory
from agent_context_hub.domain.human_messages import HumanCursor, HumanEvent
from agent_context_hub.domain.message_routes import RouteError, RouteSession
from agent_context_hub.infrastructure.client_projects import metadata_scope
from agent_context_hub.infrastructure.storage.message_routes import SqliteMessageRoutes

from .human_source import resumed_cursor, skip_snapshot, source_time
from .route_directory import InstalledRouteDirectory
from .route_sources import records, source_path

CHUNK = 256 * 1024
MAX_LINE = 8 * 1024 * 1024


def initial_cursor(session: RouteSession) -> HumanCursor:
    path = source_path(session)
    with path.open("rb") as stream:
        import os

        stat = os.fstat(stream.fileno())
        stream.seek(max(0, stat.st_size - MAX_LINE))
        tail = stream.read(MAX_LINE)
        offset = (
            stat.st_size
            if not tail or tail.endswith(b"\n")
            else (max(0, stat.st_size - MAX_LINE) + tail.rfind(b"\n") + 1)
        )
        if tail and offset == max(0, stat.st_size - MAX_LINE) and stat.st_size >= MAX_LINE:
            raise RouteError("human_record_limit")
        stream.seek(max(0, offset - 2048))
        digest = hashlib.sha256(stream.read(min(2048, offset))).hexdigest()
        turns: dict[str, dict[str, object]] = {}
        if session.endpoint == "codex":
            # Seed provenance of an already running turn, without replaying its input as events.
            for row, proof in records(session):
                # A concurrent append is not part of this cursor's initial snapshot.
                if cast(int, proof["end"]) > offset:
                    break
                try:
                    human_event(session, row, turns, 0, 0, "")
                except RouteError, ValueError, RecursionError:
                    continue
            if path.stat().st_ino != stat.st_ino or path.stat().st_size < offset:
                raise RouteError("human_source_changed")
    return HumanCursor(stat.st_ino, offset, digest, turns)


def read_human_batch(
    session: RouteSession, cursor: HumanCursor
) -> tuple[HumanCursor, tuple[HumanEvent, ...]]:
    import os

    path = source_path(session)
    turns = copy.deepcopy(cursor.turns)
    events = []
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        if stat.st_ino != cursor.inode or stat.st_size < cursor.offset:
            raise RouteError("human_source_changed")
        stream.seek(max(0, cursor.offset - 2048))
        if hashlib.sha256(stream.read(min(cursor.offset, 2048))).hexdigest() != cursor.tail_hash:
            raise RouteError("human_source_changed")
        upper, offset = stat.st_size, cursor.offset
        stream.seek(offset)
        while offset < upper and offset - cursor.offset < CHUNK:
            raw = stream.readline(min(MAX_LINE + 1, upper - offset))
            if len(raw) > MAX_LINE:
                if session.endpoint != "codex":
                    raise RouteError("human_record_limit")
                skipped = skip_snapshot(stream, raw, upper - offset)
                if skipped is None:
                    break
                offset += skipped
                continue
            if not raw.endswith(b"\n"):
                break
            try:
                record = json.loads(raw)
                if not isinstance(record, dict):
                    raise ValueError("record")
            except ValueError, UnicodeError, RecursionError:
                raise RouteError("human_record_unverified") from None
            event = human_event(
                session, record, turns, offset, offset + len(raw), hashlib.sha256(raw).hexdigest()
            )
            if event and (
                cursor.not_before is None
                or source_time(event.timestamp) >= source_time(cursor.not_before)
            ):
                events.append(event)
            offset += len(raw)
        stream.seek(max(0, offset - 2048))
        tail = hashlib.sha256(stream.read(min(offset, 2048))).hexdigest()
        if path.stat().st_ino != stat.st_ino or os.fstat(stream.fileno()).st_size < upper:
            raise RouteError("human_source_changed")
    return HumanCursor(
        stat.st_ino, offset, tail, turns, offset == upper, cursor.not_before
    ), tuple(events)


class HumanMessageObserver:
    def __init__(self, directory: RouteDirectory, ledger: SqliteMessageRoutes) -> None:
        self.directory, self.ledger = directory, ledger
        self.blocked: set[str] = set()
        self._view: dict[str, object] = {
            "state": "ready",
            "last_scan_at": None,
            "issues": [],
        }

    def view(self) -> dict[str, object]:
        return dict(self._view)

    async def anchors(self, sessions: tuple[RouteSession, ...]) -> tuple[dict[str, object], ...]:
        values: list[dict[str, object]] = []
        for session in {s.session_id: s for s in sessions}.values():
            cursor = await asyncio.to_thread(initial_cursor, session)
            values.append({"session_id": session.session_id, "cursor": asdict(cursor)})
        return tuple(values)

    async def _current(self, session: RouteSession) -> RouteSession:
        current = (
            await self.directory.identify(session.session_id, _include_permission=False)
            if isinstance(self.directory, InstalledRouteDirectory)
            else await self.directory.identify(session.session_id)
        )
        if (current.generation, current.project_key) != (
            session.generation,
            session.project_key,
        ):
            raise RouteError("human_source_changed")
        if current.source_path != session.source_path and session.endpoint != "codex":
            raise RouteError("human_source_changed")
        return current

    async def scan(self) -> set[str]:
        with metadata_scope():
            return await self._scan_snapshot()

    async def _scan_snapshot(self) -> set[str]:
        pending_issues: list[dict[str, object]] = []
        for session in await self.ledger.uninitialized_members():
            try:
                await self._current(session)
                cursor = await asyncio.to_thread(initial_cursor, session)
                await self.ledger.initialize_human_cursor(session, cursor)
            except Exception:
                pending_issues.append(
                    {"session_id": session.session_id, "code": "human_source_unverified"}
                )
        for session, before in await self.ledger.human_cursors():
            try:
                current = await self._current(session)
                after, events = await asyncio.to_thread(read_human_batch, session, before)
                await self.ledger.apply_human_events(session, before, after, events)
                if current.source_path != session.source_path and after.caught_up:
                    cursor = await asyncio.to_thread(resumed_cursor, session, current)
                    if (await self._current(current)).source_path != current.source_path:
                        raise RouteError("human_source_changed")
                    confirmed, late = await asyncio.to_thread(read_human_batch, session, after)
                    if confirmed != after:
                        await self.ledger.apply_human_events(session, after, confirmed, late)
                        continue
                    await self.ledger.resume_human_source(session, current, after, cursor)
            except RouteError as error:
                if error.code != "revision_conflict":
                    await self.ledger.human_error(session, error.code)
            except OSError, ValueError, TypeError:
                await self.ledger.human_error(session, "human_source_unverified")
        issues = pending_issues + await self.ledger.human_issues()
        self.blocked = await self.ledger.human_blocked()
        self._view = {
            "state": "blocked"
            if any(v["code"] != "human_log_catching_up" for v in issues)
            else "catching_up"
            if issues
            else "ready",
            "last_scan_at": time.time(),
            "issues": issues,
        }
        return self.blocked
