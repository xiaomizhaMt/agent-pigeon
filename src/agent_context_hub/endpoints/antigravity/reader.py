"""A coarse, bounded reader for Antigravity's local text index."""

import asyncio
import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlparse

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.record_sources import (
    MAX_MATERIALIZED,
    MAX_RECORDS,
    CapturedRecord,
    CaptureScope,
    ListedRecordSource,
    NativePosition,
    NeutralLine,
    RecordSource,
    TextPart,
)

from .snapshot import snapshot
from .wal import conversation_snapshot

NAME: Final = "antigravity"
LIMITS = ("derived_text_index", "block_order_unknown", "index_may_lag", "tools_not_indexed")


def scope_tag(keys: tuple[str, ...]) -> str:
    return hashlib.sha256(("agent-pigeon/sidecar/2:" + ",".join(sorted(keys))).encode()).hexdigest()


def valid_id(key: str) -> bool:
    try:
        return isinstance(key, str) and len(key) == 36 and str(uuid.UUID(key)) == key
    except ValueError:
        return False


def require(value: bool) -> None:
    if not value:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)


def columns(db: sqlite3.Connection, table: str, required: dict[str, str]) -> None:
    # All callers supply fixed table names, never request arguments.
    found = {x[1]: x[2].upper() for x in db.execute(f"PRAGMA table_info({table})")}
    require(all(found.get(k) == v for k, v in required.items()))


def read_stable[T](
    path: Path, read: Callable[[sqlite3.Connection], T], *, key: str | None = None
) -> T:
    for attempt in range(3):
        try:
            with conversation_snapshot(path, key) if key is not None else snapshot(path) as db:
                return read(db)
        except HubError as exc:
            if attempt == 2 or exc.code != ErrorCode.SOURCE_UNSTABLE:
                raise
            time.sleep(0.04 * (attempt + 1))
    raise HubError(ErrorCode.SOURCE_UNSTABLE)


@dataclass(frozen=True)
class Metadata:
    key: str
    title: str
    project: str | None
    directory: str
    last: float
    status: str
    steps: int


@dataclass(frozen=True)
class IndexView:
    source: RecordSource
    scope: CaptureScope
    blocks: tuple[CapturedRecord, ...]

    async def records(self) -> AsyncIterator[CapturedRecord]:
        for row in self.blocks:
            yield row


class AntigravityRecords:
    def __init__(self, enabled: tuple[str, ...], home: Path | None = None) -> None:
        if (
            len(enabled) > 100
            or len(set(enabled)) != len(enabled)
            or not all(valid_id(key) for key in enabled)
        ):
            raise HubError(ErrorCode.CONFIGURATION)
        self.enabled = enabled
        self.root = (home or Path.home()) / ".gemini" / NAME
        self.summary = self.root / "conversation_summaries.db"

    def accepts_id(self, native_id: str) -> bool:
        return native_id in self.enabled and valid_id(native_id)

    def path(self, key: str) -> Path:
        if not self.accepts_id(key):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        return self.root / "conversations" / (key + ".db")

    def _metadata(self, db: sqlite3.Connection, key: str) -> Metadata:
        if not self.accepts_id(key):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        require(db.execute("PRAGMA user_version").fetchone()[0] == 3)
        columns(
            db,
            "conversation_summaries",
            {
                "conversation_id": "TEXT",
                "title": "TEXT",
                "workspace_uris": "TEXT",
                "project_id": "TEXT",
                "status": "TEXT",
                "step_count": "INTEGER",
                "app_data_dir": "TEXT",
                "last_modified_time": "DATETIME",
                "killed": "NUMERIC",
                "not_fully_idle": "NUMERIC",
            },
        )
        data = db.execute(
            "SELECT title, workspace_uris, project_id, status, step_count, last_modified_time,"
            "killed, not_fully_idle FROM conversation_summaries "
            "WHERE conversation_id=? AND app_data_dir='antigravity' LIMIT 2",
            (key,),
        ).fetchall()
        if len(data) != 1:
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        title, workspaces, project, status, steps, stamp, killed, pending = data[0]
        require(not project or valid_id(project))
        require(isinstance(status, str) and type(steps) is int and steps >= 0)
        try:
            uris = json.loads(workspaces or "[]") or []
            require(isinstance(uris, list) and all(isinstance(x, str) for x in uris))
            directory = ""
            if uris:
                first = urlparse(uris[0])
                require(first.scheme == "file" and not first.netloc)
                directory = unquote(first.path).lstrip("/").replace("/", "\\")
            # Scratch space is a work area, not a registered project directory.
            # An IDE playground may still have an internal project ID.
            # Preserve the internal ID for verification, never display its temp path.
            if not project or (
                directory
                and any(
                    Path(directory).is_relative_to(self.root / name)
                    for name in ("scratch", "playground", "playgrounds")
                )
            ):
                directory = ""
            if directory and not Path(directory).is_absolute():
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
            last = datetime.fromisoformat(stamp).timestamp()
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT) from exc
        shown = " ".join(str(title or key).split())[:240]
        if killed:
            status = "killed"
        elif pending:
            status = "pending"
        return Metadata(key, shown, project or None, directory, last, status, steps)

    def metadata(self, key: str) -> Metadata:
        return read_stable(self.summary, lambda db: self._metadata(db, key))

    async def list_sources(self, limit: int) -> tuple[ListedRecordSource, ...]:
        if len(self.enabled) > limit:
            raise HubError(ErrorCode.SNAPSHOT_LIMIT)
        if not self.enabled:
            return ()

        def discover(db: sqlite3.Connection) -> tuple[ListedRecordSource, ...]:
            items = (self._metadata(db, k) for k in self.enabled)
            return tuple(
                ListedRecordSource(m.key, m.title, m.directory or None, m.last) for m in items
            )

        return await asyncio.to_thread(read_stable, self.summary, discover)

    @asynccontextmanager
    async def open(self, native_id: str) -> AsyncIterator[IndexView]:
        if not self.accepts_id(native_id):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        # The transaction and Windows guard close before the first archive write.
        yield await asyncio.to_thread(
            read_stable, self.summary, lambda db: self._capture(db, native_id)
        )

    def _capture(self, db: sqlite3.Connection, key: str) -> IndexView:
        meta = self._metadata(db, key)
        columns(
            db,
            "conversations_fts",
            dict.fromkeys(
                (
                    "conversation_id",
                    "chunk_index",
                    "chunk_first_step",
                    "chunk_last_step",
                    "user_body",
                    "agent_body",
                ),
                "",
            ),
        )
        source = RecordSource(
            NAME,
            key,
            f"{NAME}:{key}",
            meta.title,
            meta.directory or None,
            "antigravity.summary_fts",
            "3",
            1,
        )
        rows = db.execute(
            "SELECT chunk_index,chunk_first_step,chunk_last_step,user_body,agent_body "
            "FROM conversations_fts WHERE conversation_id=? ORDER BY chunk_first_step,"
            "chunk_index LIMIT ?",
            (key, MAX_RECORDS + 2),
        )
        digest = hashlib.sha256()
        blocks: list[CapturedRecord] = []
        seen: set[int] = set()
        last_end, total = -1, 0
        for index, start, end, human, agent in rows:
            require(type(index) is int and index not in seen)
            seen.add(index)
            if index == -1:
                require(not human and not agent)
                continue
            require(index >= 0 and type(start) is int and type(end) is int)
            require(0 <= start <= end and start > last_end)
            last_end = end
            require(all(x is None or isinstance(x, str) for x in (human, agent)))
            parts: list[TextPart] = []
            if human:
                parts.append(TextPart("user", human))
            if agent:
                parts.append(TextPart("agent", agent))
            token = json.dumps([index, start, end, human, agent], ensure_ascii=False).encode()
            total += len(token)
            if total > MAX_MATERIALIZED or len(blocks) >= MAX_RECORDS:
                raise HubError(ErrorCode.SNAPSHOT_LIMIT)
            digest.update(token)
            pos = NativePosition(
                str(index),
                str(index),
                "index_block",
                hashlib.sha256(token).hexdigest(),
                (str(start), str(end)),
            )
            line = NeutralLine("other", tuple(parts), pos, ("block_order_unknown",))
            blocks.append(CapturedRecord(line, "coarse", None, ("block_order_unknown",)))
        if not blocks and meta.steps:
            raise HubError(ErrorCode.SOURCE_UNSTABLE)
        return IndexView(
            source,
            CaptureScope(digest.hexdigest(), "derived_text_index", "block", False, LIMITS),
            tuple(blocks),
        )
