"""Single-owner SQLite connection and preserved historical schema migrations."""

import asyncio
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from typing import TypeVar

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.infrastructure.runtime.paths import StoreLayout

T = TypeVar("T")


class SqliteState:
    def __init__(self, layout: StoreLayout, store_id: str) -> None:
        self.layout = layout
        self.path = layout.child("state.sqlite")
        self.store_id = store_id
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hub-state")
        self._connection: sqlite3.Connection | None = None
        self._closed = False

    async def _run(self, operation: Callable[[], T]) -> T:
        if self._closed:
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        future = self._executor.submit(operation)
        try:
            return await asyncio.shield(asyncio.wrap_future(future))
        except sqlite3.Error as exc:
            native_code = getattr(exc, "sqlite_errorcode", 0)
            corrupt = (native_code & 0xFF) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
            code = ErrorCode.STORAGE_CORRUPT if corrupt else ErrorCode.STORAGE_UNAVAILABLE
            raise HubError(code) from exc

    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise HubError(ErrorCode.STORAGE_UNAVAILABLE)
        return self._connection

    def _open(self) -> None:
        connection = sqlite3.connect(self.path, autocommit=True, timeout=5)
        self._connection = connection
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15):
                raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
            if version == 0:
                if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
                ).fetchone():
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                connection.execute("BEGIN IMMEDIATE")
                try:
                    sql = files(__package__).joinpath("001_initial.sql").read_text(encoding="utf-8")
                    for statement in sql.split(";"):
                        if statement.strip():
                            connection.execute(statement)
                    connection.execute("INSERT INTO hub_meta VALUES (1, ?, 0)", (self.store_id,))
                    connection.execute("PRAGMA user_version=1")
                    connection.execute("COMMIT")
                    version = 1
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
            row = connection.execute("SELECT store_id FROM hub_meta WHERE id=1").fetchone()
            if row is None or row[0] != self.store_id:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            if version < 15:
                # SQLite backup captures a consistent database, including committed WAL.
                # P1 data and decisions are never discarded to initialize the archive schema.
                backup_path = self.layout.child(
                    "backups", f"state-{time.time_ns() // 1000:016d}.sqlite"
                )
                backup = sqlite3.connect(backup_path, autocommit=True)
                try:
                    connection.backup(backup)
                finally:
                    backup.close()
                connection.execute("BEGIN IMMEDIATE")
                try:
                    migrations = {
                        2: "002_archives.sql",
                        3: "003_sync.sql",
                        4: "004_runtime_identity.sql",
                        5: "005_native_hooks.sql",
                        6: "006_controls_recovery.sql",
                        7: "007_read_copies.sql",
                        8: "008_legacy_retention.sql",
                        9: "009_messaging_peers.sql",
                        10: "010_messaging_tasks.sql",
                        11: "011_session_messages.sql",
                        12: "012_human_budget.sql",
                        13: "013_reply_reads.sql",
                        14: "014_archive_capture.sql",
                        15: "015_archive_prune.sql",
                    }
                    for next_version in range(version + 1, 16):
                        sql = (
                            files(__package__)
                            .joinpath(migrations[next_version])
                            .read_text(encoding="utf-8")
                        )
                        for statement in sql.split(";"):
                            if statement.strip():
                                connection.execute(statement)
                        if next_version == 8:
                            from .retention import migrate

                            connection.execute("PRAGMA secure_delete=ON")
                            migrate(connection)
                        if next_version == 14:
                            from .archive_capture_migration import migrate_capture

                            migrate_capture(connection)
                        connection.execute(f"PRAGMA user_version={next_version}")
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise HubError(ErrorCode.STORAGE_UNAVAILABLE)
            connection.execute("PRAGMA synchronous=FULL")
        except BaseException:
            connection.close()
            self._connection = None
            raise

    async def open(self) -> None:
        await self._run(self._open)

    async def close(self) -> None:
        if self._closed:
            return
        try:

            def close_connection() -> None:
                if self._connection is not None:
                    self._connection.close()
                    self._connection = None

            await self._run(close_connection)
        finally:
            self._closed = True
            await asyncio.to_thread(self._executor.shutdown, wait=True)

    async def metadata(self) -> tuple[str, int]:
        def read() -> tuple[str, int]:
            row = (
                self._db().execute("SELECT store_id,generation FROM hub_meta WHERE id=1").fetchone()
            )
            if row is None or row[0] != self.store_id:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return str(row[0]), int(row[1])

        return await self._run(read)
