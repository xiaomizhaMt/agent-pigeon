"""Authoritative selection/snapshot ledger; the browse projection alone is replaceable."""

import json
from dataclasses import asdict

from agent_context_hub.domain.archive import Projection, SelectedSource, SnapshotEntry
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ObjectRef, SourceSession

from .archive_codec import ArchiveCodec, source_session
from .sqlite import SqliteState


class SqliteArchives:
    def __init__(self, state: SqliteState) -> None:
        self.state = state
        self.codec = ArchiveCodec()

    async def select(self, source_key: str, source: SourceSession) -> None:
        payload = json.dumps(asdict(source), ensure_ascii=False, allow_nan=False)
        await self.state._run(
            lambda: self.state._db().execute(
                "INSERT INTO archive_sources(source_key,source_json) VALUES (?,?) "
                "ON CONFLICT(source_key) DO UPDATE SET source_json=excluded.source_json",
                (source_key, payload),
            )
        )

    async def selected(self) -> tuple[SelectedSource, ...]:
        def read() -> tuple[SelectedSource, ...]:
            try:
                return tuple(
                    SelectedSource(r[0], source_session(json.loads(r[1])), r[2], r[3], r[4])
                    for r in self.state._db().execute(
                        "SELECT source_key,source_json,latest_snapshot,last_checked,last_error "
                        "FROM archive_sources ORDER BY rowid"
                    )
                )
            except (ValueError, KeyError, TypeError) as exc:
                raise HubError(ErrorCode.STORAGE_CORRUPT) from exc

        return await self.state._run(read)

    def _entry(self, snapshot_id: str) -> SnapshotEntry:
        row = (
            self.state._db()
            .execute(
                "SELECT snapshot_id,source_key,manifest_sha256,manifest_size,"
                "captured_at,complete_end "
                "FROM archive_snapshots WHERE snapshot_id=?",
                (snapshot_id,),
            )
            .fetchone()
        )
        if row is None:
            raise HubError(ErrorCode.NOT_FOUND)
        return SnapshotEntry(row[0], row[1], ObjectRef(row[2], row[3]), row[4], row[5])

    async def get_snapshot(self, snapshot_id: str) -> SnapshotEntry:
        return await self.state._run(lambda: self._entry(snapshot_id))

    async def latest(self, source_key: str) -> SnapshotEntry | None:
        def read() -> SnapshotEntry | None:
            row = (
                self.state._db()
                .execute(
                    "SELECT latest_snapshot FROM archive_sources WHERE source_key=?", (source_key,)
                )
                .fetchone()
            )
            return self._entry(row[0]) if row and row[0] else None

        return await self.state._run(read)

    async def commit(self, entry: SnapshotEntry, projection: Projection) -> None:
        payload = self.codec.encode_projection(projection)

        def write() -> None:
            db = self.state._db()
            db.execute("BEGIN IMMEDIATE")
            try:
                # A replay of the same snapshot ID must refer to the exact same immutable result.
                old = db.execute(
                    "SELECT manifest_sha256 FROM archive_snapshots WHERE snapshot_id=?",
                    (entry.snapshot_id,),
                ).fetchone()
                if old:
                    if old[0] != entry.manifest.sha256:
                        raise HubError(ErrorCode.STORAGE_CORRUPT)
                else:
                    db.execute(
                        "INSERT INTO archive_snapshots VALUES (?,?,?,?,?,?)",
                        (
                            entry.snapshot_id,
                            entry.source_key,
                            entry.manifest.sha256,
                            entry.manifest.size,
                            entry.captured_at,
                            entry.complete_end,
                        ),
                    )
                    db.execute(
                        "INSERT INTO archive_index VALUES (?,?)", (entry.snapshot_id, payload)
                    )
                    db.execute(
                        "UPDATE archive_sources SET latest_snapshot=?,last_checked=?,"
                        "last_error=NULL "
                        "WHERE source_key=?",
                        (entry.snapshot_id, entry.captured_at, entry.source_key),
                    )
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

        await self.state._run(write)

    async def checked(self, source_key: str, at: float, error: str | None) -> None:
        await self.state._run(
            lambda: self.state._db().execute(
                "UPDATE archive_sources SET last_checked=?,last_error=? WHERE source_key=?",
                (at, error, source_key),
            )
        )

    async def indexed(self, snapshot_id: str) -> Projection | None:
        def read() -> Projection | None:
            row = (
                self.state._db()
                .execute("SELECT projection FROM archive_index WHERE snapshot_id=?", (snapshot_id,))
                .fetchone()
            )
            if row is None:
                return None
            try:
                return self.codec.decode_projection(row[0])
            except HubError:
                return None

        return await self.state._run(read)

    async def index(self, snapshot_id: str, projection: Projection) -> None:
        payload = self.codec.encode_projection(projection)
        await self.state._run(
            lambda: self.state._db().execute(
                "INSERT INTO archive_index VALUES (?,?) "
                "ON CONFLICT(snapshot_id) DO UPDATE SET projection=excluded.projection",
                (snapshot_id, payload),
            )
        )
