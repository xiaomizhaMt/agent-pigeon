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
from typing import Final, Literal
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

from .wal import conversation_snapshot

NAME: Final = "antigravity"
LIMITS = ("derived_text_index", "block_order_unknown", "index_may_lag", "tools_not_indexed")


type SessionScope = tuple[str, ...] | Literal["all_local"]


def scope_tag(keys: SessionScope) -> str:
    # Bind to the policy, never a changing directory listing. Preserve old ID digests.
    if keys == "all_local":
        return hashlib.sha256(b"agent-pigeon/sidecar/3:all_local").hexdigest()
    return hashlib.sha256(("agent-pigeon/sidecar/2:" + ",".join(sorted(keys))).encode()).hexdigest()


def valid_id(key: str) -> bool:
    try:
        return isinstance(key, str) and len(key) == 36 and str(uuid.UUID(key)) == key
    except ValueError:
        return False


def require(value: bool) -> None:
    if not value:
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)


def project_id(value: object) -> str | None:
    # Desktop uses this reserved value for chats outside any project.
    if value in (None, "", "outside-of-project"):
        return None
    if not isinstance(value, str) or not valid_id(value):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    return value


def project_key(value: object) -> str:
    project = project_id(value)
    return f"{NAME}:{project}" if project else "client-projectless"


def columns(db: sqlite3.Connection, table: str, required: dict[str, str]) -> None:
    # All callers supply fixed table names, never request arguments.
    found = {x[1]: x[2].upper() for x in db.execute(f"PRAGMA table_info({table})")}
    require(all(found.get(k) == v for k, v in required.items()))


def read_stable[T](
    path: Path, read: Callable[[sqlite3.Connection], T], *, key: str | None = None
) -> T:
    for attempt in range(3):
        try:
            with conversation_snapshot(path, key) as db:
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
    def __init__(self, enabled: SessionScope, home: Path | None = None) -> None:
        if enabled != "all_local" and (
            not isinstance(enabled, tuple)
            or len(enabled) > 100
            or not all(valid_id(key) for key in enabled)
            or len(set(enabled)) != len(enabled)
        ):
            raise HubError(ErrorCode.CONFIGURATION)
        self.enabled = enabled
        self.root = (home or Path.home()) / ".gemini" / NAME
        self.summary = self.root / "conversation_summaries.db"

    def accepts_id(self, native_id: str) -> bool:
        # This is a quick scope check only. Every actual access must also match
        # a unique main chat in the local index and, for messages, a verified DB.
        if not valid_id(native_id):
            return False
        if self.enabled != "all_local":
            return native_id in self.enabled
        try:
            self._backing(native_id)
        except (OSError, HubError):
            return False
        return True

    def _backing(self, key: str) -> None:
        # The older .pb format can expose an index, but cannot prove delivery.
        folder = self.root / "conversations"
        primary = folder / (key + ".db")
        self._local_file(primary if primary.exists() else folder / (key + ".pb"))

    def path(self, key: str) -> Path:
        if not self.accepts_id(key):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        path = self.root / "conversations" / (key + ".db")
        if self.enabled == "all_local":
            self._local_file(path)
        return path

    @staticmethod
    def _local_file(path: Path) -> None:
        try:
            if (
                not path.is_absolute() or path.drive.startswith("\\\\")
                or not path.is_file() or path.stat().st_nlink != 1
                or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))
            ):
                raise HubError(ErrorCode.PATH_UNAVAILABLE)
        except OSError as exc:
            raise HubError(ErrorCode.PATH_UNAVAILABLE) from exc

    def _layout(self, db: sqlite3.Connection) -> None:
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
        if self.enabled == "all_local":
            columns(db, "conversation_summaries", {
                "parent_conversation_id": "TEXT", "nesting_depth": "INTEGER",
            })

    def _rows(self, db: sqlite3.Connection, key: str | None) -> sqlite3.Cursor:
        self._layout(db)
        fields = (
            "conversation_id, title, workspace_uris, project_id, status, step_count, "
            "last_modified_time, killed, not_fully_idle"
        )
        if self.enabled == "all_local":
            fields += ", parent_conversation_id, nesting_depth"
        sql = f"SELECT {fields} FROM conversation_summaries WHERE app_data_dir='antigravity'"
        if key is not None:
            return db.execute(sql + " AND conversation_id=? LIMIT 2", (key,))
        return db.execute(sql)

    def _metadata(self, db: sqlite3.Connection, key: str) -> Metadata:
        if not self.accepts_id(key):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        data = self._rows(db, key).fetchall()
        if len(data) != 1:
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        return self._decode(data[0])

    def _decode(self, row: sqlite3.Row) -> Metadata:
        key, title, workspaces, project, status, steps, stamp, killed, pending = row[:9]
        if not self.accepts_id(key):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        if self.enabled == "all_local" and (row[9] not in (None, "") or row[10] != 0):
            raise HubError(ErrorCode.PATH_UNAVAILABLE)
        project = project_id(project)
        require(isinstance(status, str) and type(steps) is int and steps >= 0)
        try:
            uris = json.loads(workspaces or "[]") or []
            require(isinstance(uris, list) and all(isinstance(x, str) for x in uris))
            directory = ""
            for index, uri in enumerate(uris):
                entry = urlparse(uri)
                require(entry.scheme == "file" and not entry.netloc)
                path = unquote(entry.path).removeprefix("/").replace("/", "\\")
                if self.enabled == "all_local":
                    # Check every workspace, even when a scratch directory is hidden.
                    require(Path(path).is_absolute() and not path.startswith("\\"))
                if index == 0:
                    directory = path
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
        except (ValueError, TypeError, OverflowError, OSError, AttributeError) as exc:
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT) from exc
        shown = " ".join(str(title or key).split())[:240]
        if killed:
            status = "killed"
        elif pending:
            status = "pending"
        return Metadata(key, shown, project or None, directory, last, status, steps)

    def metadata(self, key: str) -> Metadata:
        return read_stable(self.summary, lambda db: self._metadata(db, key))

    def inventory(self, limit: int | None = None) -> tuple[Metadata, ...]:
        """Enumerate main chats from a fresh index transaction. Never open chat bodies here."""
        scope = self.enabled
        if not scope:
            return ()

        def discover(db: sqlite3.Connection) -> tuple[Metadata, ...]:
            if scope != "all_local":
                if limit is not None and len(scope) > limit:
                    raise HubError(ErrorCode.SNAPSHOT_LIMIT)
                listed = []
                for key in scope:
                    try:
                        listed.append(self._metadata(db, key))
                    except HubError as exc:
                        if exc.code != ErrorCode.PATH_UNAVAILABLE:
                            raise
                return tuple(listed)
            seen: set[str] = set()
            items: dict[str, Metadata] = {}
            for row in self._rows(db, None):
                key = row[0]
                if not valid_id(key):
                    continue
                if key in seen:
                    items.pop(key, None)
                    continue
                seen.add(key)
                try:
                    items[key] = self._decode(row)
                except (HubError, ValueError, TypeError, OSError):
                    # One stale or foreign entry cannot suppress unrelated verified chats.
                    continue
            if limit is not None and len(items) > limit:
                raise HubError(ErrorCode.SNAPSHOT_LIMIT)
            return tuple(items.values())

        return read_stable(self.summary, discover)

    async def list_sources(self, limit: int) -> tuple[ListedRecordSource, ...]:
        items = await asyncio.to_thread(self.inventory, limit)
        return tuple(
            ListedRecordSource(m.key, m.title, m.directory or None, m.last) for m in items
        )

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
