"""Authoritative selection/snapshot ledger; the browse projection alone is replaceable."""

import json
from dataclasses import asdict

from agent_context_hub.domain.archive import Projection, SelectedSource, SnapshotEntry
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ObjectRef, SourceSession
from agent_context_hub.domain.record_sources import RecordSource
from agent_context_hub.domain.source_catalog import ArchiveSourceInfo

from .archive_codec import ArchiveCodec, archived_source
from .record_format import source_document
from .sqlite import SqliteState


class SqliteArchives:
    def __init__(self, state: SqliteState) -> None:
        self.state = state
        self.codec = ArchiveCodec()

    async def select(self, source_key: str, source: SourceSession, *, promote: bool = True) -> None:
        # On-demand reads preserve historical capture flags; legacy selection may promote them.
        payload = json.dumps(asdict(source), ensure_ascii=False, allow_nan=False)
        mode = "continuous" if promote else "on_demand"
        await self.state._run(
            lambda: self.state._db().execute(
                "INSERT INTO archive_sources(source_key,source_json,capture_mode) VALUES (?,?,?) "
                "ON CONFLICT(source_key) DO UPDATE SET source_json=excluded.source_json, "
                "capture_mode=CASE WHEN ? THEN 'continuous' ELSE archive_sources.capture_mode END",
                (source_key, payload, mode, promote),
            )
        )

    async def selected(self) -> tuple[SelectedSource, ...]:
        def read() -> tuple[SelectedSource, ...]:
            try:
                result = []
                for row in self.state._db().execute(
                    "SELECT source_key,source_json,latest_snapshot,last_checked,last_error "
                    "FROM archive_sources WHERE capture_mode='continuous' ORDER BY rowid"
                ):
                    source = archived_source(row[1])
                    if isinstance(source, RecordSource):
                        raise HubError(ErrorCode.STORAGE_CORRUPT)
                    result.append(SelectedSource(row[0], source, row[2], row[3], row[4]))
                return tuple(result)
            except (ValueError, KeyError, TypeError) as exc:
                raise HubError(ErrorCode.STORAGE_CORRUPT) from exc

        return await self.state._run(read)

    async def sources(self) -> tuple[ArchiveSourceInfo, ...]:
        """List recorded sources without promoting, observing or capturing any source."""

        def read() -> tuple[ArchiveSourceInfo, ...]:
            result = []
            for row in self.state._db().execute(
                "SELECT a.source_key,a.source_json,a.capture_mode,a.latest_snapshot,"
                "a.last_checked,a.last_error,s.snapshot_id,s.captured_at,p.snapshot_id "
                "FROM archive_sources a LEFT JOIN archive_snapshots s "
                "ON s.snapshot_id=a.latest_snapshot LEFT JOIN archive_pruned_snapshots p "
                "ON p.snapshot_id=a.latest_snapshot ORDER BY a.source_key"
            ):
                if row[2] not in ("continuous", "on_demand"):
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                source = archived_source(row[1])
                if isinstance(source, RecordSource) and row[2] != "on_demand":
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                result.append(
                    ArchiveSourceInfo(
                        row[0],
                        source,
                        row[2],
                        row[3],
                        "none"
                        if row[3] is None
                        else "missing"
                        if row[6] is None
                        else "pruned"
                        if row[8] is not None
                        else "present",
                        row[7],
                        row[4],
                        row[5],
                    )
                )
            return tuple(result)

        try:
            return await self.state._run(read)
        except (ValueError, KeyError, TypeError) as exc:
            raise HubError(ErrorCode.STORAGE_CORRUPT) from exc

    def _entry(self, snapshot_id: str) -> SnapshotEntry:
        row = (
            self.state._db()
            .execute(
                "SELECT s.snapshot_id,s.source_key,s.manifest_sha256,s.manifest_size,"
                "s.captured_at,s.complete_end,p.snapshot_id,"
                "CASE WHEN json_valid(a.source_json) THEN CASE "
                "WHEN json_type(a.source_json,'$.format_version') IS NOT NULL "
                "THEN a.source_json END END "
                "FROM archive_snapshots s LEFT JOIN archive_pruned_snapshots p "
                "ON p.snapshot_id=s.snapshot_id LEFT JOIN archive_sources a "
                "ON a.source_key=s.source_key WHERE s.snapshot_id=?",
                (snapshot_id,),
            )
            .fetchone()
        )
        if row is None:
            raise HubError(ErrorCode.NOT_FOUND)
        if row[6] is not None:
            raise HubError(ErrorCode.SNAPSHOT_PRUNED)
        source = archived_source(row[7]) if row[7] is not None else None
        return SnapshotEntry(
            row[0],
            row[1],
            ObjectRef(row[2], row[3]),
            row[4],
            row[5],
            source.identity if isinstance(source, RecordSource) else None,
        )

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

    async def latest_record_id(self, source_key: str) -> str | None:
        """A new full capture may link to a pruned snapshot without opening its objects."""
        def read() -> str | None:
            row = self.state._db().execute(
                "SELECT a.latest_snapshot,s.source_key FROM archive_sources a "
                "LEFT JOIN archive_snapshots s ON s.snapshot_id=a.latest_snapshot "
                "WHERE a.source_key=?", (source_key,),
            ).fetchone()
            if row is None or row[0] is None:
                return None
            if row[1] != source_key:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            return str(row[0])
        return await self.state._run(read)

    async def commit(self, entry: SnapshotEntry) -> None:
        def write() -> None:
            db = self.state._db()
            db.execute("BEGIN IMMEDIATE")
            try:
                if (
                    db.execute(
                        "SELECT 1 FROM archive_pruned_snapshots WHERE snapshot_id=?",
                        (entry.snapshot_id,),
                    ).fetchone()
                    is not None
                ):
                    raise HubError(ErrorCode.SNAPSHOT_PRUNED)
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

    async def commit_records(
        self, source: RecordSource, entry: SnapshotEntry, previous_snapshot: str | None
    ) -> None:
        """Publish the source, snapshot and latest pointer together under the write lock."""
        payload = source_document(source)

        def write() -> None:
            db = self.state._db()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT source_json,capture_mode,latest_snapshot FROM archive_sources "
                    "WHERE source_key=?",
                    (entry.source_key,),
                ).fetchone()
                if row is None:
                    if previous_snapshot is not None:
                        raise HubError(ErrorCode.SOURCE_UNSTABLE)
                    db.execute(
                        "INSERT INTO archive_sources(source_key,source_json,capture_mode) "
                        "VALUES(?,?,'on_demand')",
                        (entry.source_key, payload),
                    )
                else:
                    old = archived_source(row[0])
                    if (
                        not isinstance(old, RecordSource)
                        or old.identity != source.identity
                        or row[1] != "on_demand"
                        or row[2] != previous_snapshot
                    ):
                        raise HubError(ErrorCode.SOURCE_UNSTABLE)
                db.execute(
                    "INSERT INTO archive_snapshots VALUES(?,?,?,?,?,?)",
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
                    "UPDATE archive_sources SET source_json=?,latest_snapshot=?,"
                    "last_checked=?,last_error=NULL WHERE source_key=?",
                    (payload, entry.snapshot_id, entry.captured_at, entry.source_key),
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
