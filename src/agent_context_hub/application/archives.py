"""Selected-source capture and independent browsing. No pairing or delivery side effects."""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Coroutine, Iterator
from dataclasses import dataclass
from typing import TypeVar

from agent_context_hub.domain.archive import (
    ArchivedDependency,
    ArchiveGap,
    BranchSummary,
    BranchView,
    BrowseCursor,
    Dependency,
    Discovery,
    FileObservation,
    GapSummary,
    MetadataPage,
    Projection,
    ReadEvidence,
    RecordInfo,
    RecordPointer,
    SelectedSource,
    SnapshotEntry,
    SnapshotManifest,
    branch_records,
    metadata_page,
    page_records,
    summarize_gaps,
)
from agent_context_hub.domain.endpoints import ContextSourceIdentity
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import ByteRange, ObjectRef, SourceSession
from agent_context_hub.domain.record_snapshots import RecordEvidence, RecordManifest, RecordView
from agent_context_hub.domain.record_sources import MAX_INDEX, RecordSource

from .archive_selection import ContextSelection, select_recent
from .core_ports import (
    ArchiveCatalogPort,
    ArchiveCodecPort,
    ArchivePort,
    Clock,
    Diagnostics,
    Identifiers,
    SourcePort,
)

T = TypeVar("T")


@dataclass(frozen=True)
class ReadPage:
    pointer: RecordPointer
    offset: int
    data: bytes
    next_offset: int | None
    total_bytes: int


@dataclass(frozen=True)
class SessionRecord:
    record: RecordInfo
    data: bytes
    offset: int
    complete: bool


@dataclass(frozen=True)
class SessionPage:
    snapshot_id: str
    source_key: str
    source_generation: str
    branch: str
    records: tuple[SessionRecord, ...]
    next_cursor: BrowseCursor | None
    total: int
    gaps: tuple[ArchiveGap, ...]
    branches: tuple[BranchView, ...]
    gap_summary: tuple[GapSummary, ...]
    gap_total: int
    branch_total: int


@dataclass(frozen=True)
class SnapshotOverview:
    snapshot_id: str
    source_key: str
    source: SourceSession | RecordSource
    source_generation: str
    previous_snapshot: str | None
    captured_at: float
    evidence: ReadEvidence | RecordEvidence
    record_count: int
    object_count: int
    dependency_count: int
    projection: ObjectRef
    gap_summary: tuple[GapSummary, ...]
    gap_total: int
    format_version: int


@dataclass(frozen=True)
class DependencyInfo:
    index: int
    source: Dependency
    size: int
    sha256: str | None
    status: str
    source_error: str | None
    observation: FileObservation | None
    object_count: int


@dataclass(frozen=True)
class Verification:
    snapshot_id: str
    status: str
    source_status: str
    gap_summary: tuple[GapSummary, ...]
    gap_total: int
    interpretation_complete: bool
    active_view_confirmed: bool = False


def _object_spans(
    references: tuple[ObjectRef, ...], span: ByteRange
) -> Iterator[tuple[ObjectRef, ByteRange]]:
    position = 0
    for ref in references:
        start = max(0, span.start - position)
        end = min(ref.size, span.end - position)
        if start < end:
            yield ref, ByteRange(start, end)
        position += ref.size
        if position >= span.end:
            break


_READ_CACHE_OBJECTS = 4
_READ_CACHE_BYTES = 4 * 1024 * 1024


class SnapshotReader:
    """Read indexed records using the verified manifest and projection for one operation."""

    def __init__(
        self, objects: ArchivePort, manifest: SnapshotManifest | RecordManifest,
        projection: Projection, *, materialized: tuple[bytes, ...] | None = None,
    ) -> None:
        self.manifest = manifest
        self.projection = projection
        self._objects = objects
        self._materialized = materialized
        self._cache: OrderedDict[ObjectRef, bytes] = OrderedDict()

    async def _block(self, ref: ObjectRef) -> bytes:
        block = self._cache.get(ref)
        if block is not None:
            self._cache.move_to_end(ref)
            return block
        # A whole-object read verifies its length and digest before it can enter the cache.
        block = await self._objects.read(ref)
        if ref.size <= _READ_CACHE_BYTES:
            self._cache[ref] = block
            while (
                len(self._cache) > _READ_CACHE_OBJECTS
                or sum(key.size for key in self._cache) > _READ_CACHE_BYTES
            ):
                self._cache.popitem(last=False)
        return block

    async def record_bytes(self, record: RecordInfo) -> bytes:
        records = self.projection.records
        if not 1 <= record.ordinal <= len(records):
            raise HubError(ErrorCode.NOT_FOUND)
        if records[record.ordinal - 1] != record:
            raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
        if self._materialized is not None:
            raw = self._materialized[record.ordinal - 1]
        else:
            data = bytearray()
            for ref, local in _object_spans(self.manifest.objects, record.position):
                block = await self._block(ref)
                data.extend(memoryview(block)[local.start : local.end])
            raw = bytes(data)
        if (
            len(raw) != record.position.end - record.position.start
            or self._objects.digest(raw) != record.sha256
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        return raw


class ArchiveService:
    def __init__(
        self,
        sources: SourcePort,
        objects: ArchivePort,
        catalog: ArchiveCatalogPort,
        codec: ArchiveCodecPort,
        clock: Clock,
        ids: Identifiers,
        diagnostics: Diagnostics,
    ) -> None:
        self.sources = sources
        self.objects = objects
        self.catalog = catalog
        self.codec = codec
        self.clock = clock
        self.ids = ids
        self.diagnostics = diagnostics
        self._lock = asyncio.Lock()
        self._operations: set[asyncio.Task[object]] = set()
        self._closing = False
        self._observations: dict[str, tuple[FileObservation, float]] = {}
        self._discovered: dict[str, tuple[SourceSession, float]] = {}

    def _log(self, event: str, **identifiers: str | int) -> None:
        try:
            self.diagnostics.record(event, **identifiers)
        except Exception:
            pass

    async def _complete(self, operation: Coroutine[object, object, T]) -> T:
        if self._closing:
            operation.close()
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        task = asyncio.create_task(operation)
        self._operations.add(task)

        def done(value: asyncio.Task[T]) -> None:
            self._operations.discard(value)
            if not value.cancelled():
                value.exception()

        task.add_done_callback(done)
        return await asyncio.shield(task)

    async def list_sessions(self, roots: tuple[str, ...] = ()) -> Discovery:
        found = await self.sources.list_sessions(roots)
        now = self.clock.now()
        self._discovered = {
            self.sources.source_key(source): (source, now) for source in found.sessions
        }
        return found

    async def select_discovered(self, source_key: str) -> SnapshotManifest:
        item = self._discovered.get(source_key)
        if item is None or not 0 <= self.clock.now() - item[1] < 300:
            raise HubError(ErrorCode.STALE_DECISION)
        source = await self.sources.probe(item[0].source_locator)
        if self.sources.source_key(source) != source_key:
            raise HubError(ErrorCode.TARGET_CHANGED)
        # The normal selection path re-probes and persists the source; never trust a caller path.
        return await self._complete(
            self._select_and_capture(source.source_locator, expected_key=source_key)
        )

    async def selected(self) -> tuple[SelectedSource, ...]:
        return await self.catalog.selected()

    async def archive_selected(self, locator: str) -> SnapshotManifest:
        return await self._complete(self._select_and_capture(locator))

    async def archive_for_read(self, locator: str) -> SnapshotManifest:
        """Capture once without registering background collection."""
        return await self._complete(self._select_and_capture(locator, promote=False))

    async def _select_and_capture(
        self, locator: str, *, expected_key: str | None = None, promote: bool = True
    ) -> SnapshotManifest:
        async with self._lock:
            source = await self.sources.probe(locator)
            key = self.sources.source_key(source)
            if expected_key is not None and key != expected_key:
                raise HubError(ErrorCode.TARGET_CHANGED)
            await self.catalog.select(key, source, promote=promote)
            return await self._capture_checked(key, source)

    async def _chunks(self, references: tuple[ObjectRef, ...]) -> AsyncIterator[bytes]:
        for reference in references:
            yield await self.objects.read(reference)

    async def archive_records(self, identity: ContextSourceIdentity) -> RecordManifest:
        return await self._complete(self._capture_records(identity))

    async def _capture_records(self, identity: ContextSourceIdentity) -> RecordManifest:
        async with self._lock:
            key = self.codec.records.source_key(identity)
            selected = self.sources.open(identity)
            previous = await self.catalog.latest_record_id(key)
            async with selected as reader:
                staged = await self.codec.records.prepare(
                    reader,
                    identity,
                    self.ids.new(),
                    self.ids.new(),
                    previous,
                    self.clock.now(),
                )
            # The reader is closed and the whole capture validated before the first publication.
            for packet in (*staged.objects, staged.manifest_object):
                if await self._store(packet.data) != packet.reference:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
            manifest = staged.manifest
            entry = SnapshotEntry(
                manifest.snapshot_id,
                key,
                staged.manifest_object.reference,
                manifest.captured_at,
                manifest.evidence.materialized_size,
                identity,
            )
            await self.catalog.commit_records(manifest.source, entry, manifest.previous_snapshot)
            return manifest

    async def record_view(self, manifest: RecordManifest) -> RecordView:
        return await self.codec.records.view(manifest, self.objects)

    @staticmethod
    def select_record_scope(
        manifest: RecordManifest, last_turns: int | None = None
    ) -> ContextSelection:
        info = manifest.evidence
        return select_recent(
            manifest.record_count,
            last_turns=last_turns,
            prompts=None,
            representation=info.representation,
            native_unit=info.selection_unit,
            coverage_complete=info.coverage_complete,
            limits=info.limits,
        )

    async def manifest(self, snapshot_id: str) -> SnapshotManifest | RecordManifest:
        entry = await self.catalog.get_snapshot(snapshot_id)
        if entry.record_source is not None and entry.manifest.size > MAX_INDEX:
            raise HubError(ErrorCode.SNAPSHOT_LIMIT)
        manifest = self.codec.decode_manifest(await self.objects.read(entry.manifest))
        if isinstance(manifest, RecordManifest):
            if (
                entry.record_source != manifest.source.identity
                or manifest.source_key != self.codec.records.source_key(manifest.source.identity)
            ):
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            end = manifest.evidence.materialized_size
        else:
            if entry.record_source is not None:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            end = manifest.evidence.complete_end
        if (
            manifest.snapshot_id != snapshot_id
            or manifest.source_key != entry.source_key
            or end != entry.complete_end
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        return manifest

    async def evidence(
        self, snapshot_id: str
    ) -> tuple[SnapshotManifest | RecordManifest, Projection, tuple[tuple[RecordInfo, bytes], ...]]:
        """Internal bounded-record evidence; public browsing remains paginated."""
        manifest = await self.manifest(snapshot_id)
        if isinstance(manifest, RecordManifest):
            view = await self.record_view(manifest)
            records_with_lines = zip(view.projection.records, view.lines, strict=True)
            return manifest, view.projection, tuple(records_with_lines)
        projection = await self._projection(manifest)
        records = []
        for record in projection.records:
            raw = await self._range(manifest.objects, record.position)
            if self.objects.digest(raw) != record.sha256:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            records.append((record, raw))
        return manifest, projection, tuple(records)

    async def snapshot_reader(self, snapshot_id: str) -> SnapshotReader:
        manifest = await self.manifest(snapshot_id)
        if isinstance(manifest, RecordManifest):
            view = await self.record_view(manifest)
            return SnapshotReader(self.objects, manifest, view.projection, materialized=view.lines)
        return SnapshotReader(self.objects, manifest, await self._projection(manifest))

    async def record_bytes(self, snapshot_id: str, record: RecordInfo) -> bytes:
        """Verify one indexed record without materializing the whole native log."""
        reader = await self.snapshot_reader(snapshot_id)
        return await reader.record_bytes(record)

    @staticmethod
    def overview(manifest: SnapshotManifest | RecordManifest) -> SnapshotOverview:
        return SnapshotOverview(
            manifest.snapshot_id,
            manifest.source_key,
            manifest.source,
            manifest.source_generation,
            manifest.previous_snapshot,
            manifest.captured_at,
            manifest.evidence,
            manifest.record_count,
            len(manifest.objects),
            len(manifest.dependencies),
            manifest.projection,
            summarize_gaps(manifest.gaps),
            len(manifest.gaps),
            manifest.format_version,
        )

    async def gap_page(
        self, snapshot_id: str, start: int = 0, limit: int = 20
    ) -> MetadataPage[ArchiveGap]:
        manifest = await self.manifest(snapshot_id)
        return metadata_page(snapshot_id, manifest.gaps, start, limit)

    async def branch_page(
        self, snapshot_id: str, start: int = 0, limit: int = 20
    ) -> MetadataPage[BranchSummary]:
        projection = await self._projection(await self.manifest(snapshot_id))
        summaries = tuple(
            BranchSummary(b.branch_id, len(b.records), b.status) for b in projection.branches
        )
        return metadata_page(snapshot_id, summaries, start, limit)

    async def dependency_page(
        self, snapshot_id: str, start: int = 0, limit: int = 20
    ) -> MetadataPage[DependencyInfo]:
        manifest = await self.manifest(snapshot_id)
        page = metadata_page(snapshot_id, manifest.dependencies, start, limit)
        values = tuple(
            DependencyInfo(
                start + i,
                d.source,
                d.size,
                d.sha256,
                d.status,
                d.source_error,
                d.observation,
                len(d.objects),
            )
            for i, d in enumerate(page.items)
        )
        return MetadataPage(snapshot_id, values, start, page.total, page.next_start)

    async def _store(self, body: bytes) -> ObjectRef:
        # Storage adapters must not leak a path/source code into the recoverable source path.
        try:
            return await self.objects.put(body)
        except HubError as exc:
            if exc.code in (ErrorCode.STORAGE_CORRUPT, ErrorCode.STORAGE_UNAVAILABLE):
                raise
            raise HubError(ErrorCode.STORAGE_UNAVAILABLE) from exc
        except OSError as exc:
            raise HubError(ErrorCode.STORAGE_UNAVAILABLE) from exc

    async def _projection(self, manifest: SnapshotManifest | RecordManifest) -> Projection:
        if isinstance(manifest, RecordManifest):
            return (await self.record_view(manifest)).projection
        try:
            projection = self.codec.decode_projection(await self.objects.read(manifest.projection))
        except HubError as error:
            if error.code not in (ErrorCode.STORAGE_CORRUPT, ErrorCode.STORAGE_UNAVAILABLE):
                raise
            cached = await self.catalog.indexed(manifest.snapshot_id)
            if cached is None:
                raise error
            encoded = self.codec.encode_projection(cached)
            if (
                len(encoded) != manifest.projection.size
                or self.objects.digest(encoded) != manifest.projection.sha256
            ):
                raise error
            projection = cached
        if (
            len(projection.records) != manifest.record_count
            or (projection.records[-1].position.end if projection.records else 0)
            != manifest.evidence.observation.size
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        return projection

    async def _dependency(
        self, source: SourceSession, dependency: Dependency
    ) -> ArchivedDependency:
        references: list[ObjectRef] = []
        try:
            path = self.sources.dependency_path(source, dependency.locator, dependency.session_id)
        except HubError as exc:
            if exc.code != ErrorCode.PATH_UNAVAILABLE:
                raise
            return ArchivedDependency(dependency, (), 0, None, "path_rejected")
        try:
            async with self.sources.open(path) as reader:
                while raw := await reader.read():
                    references.append(await self._store(raw))
                evidence = await reader.finish()
            return ArchivedDependency(
                dependency,
                tuple(references),
                evidence.observation.size,
                evidence.sha256,
                "archived",
                evidence.observation,
            )
        except HubError as exc:
            if exc.code not in (ErrorCode.PATH_UNAVAILABLE, ErrorCode.SOURCE_UNSTABLE):
                raise
            return ArchivedDependency(dependency, (), 0, None, exc.code.value)

    async def _retained_dependency(
        self, current: ArchivedDependency, previous: ArchivedDependency, same_record: bool
    ) -> ArchivedDependency:
        if (
            not same_record
            or not previous.available
            or current.status not in ("path_unavailable", "source_unstable")
        ):
            return current
        actual = await self.objects.digest_parts(previous.objects)
        if actual.sha256 != previous.sha256 or actual.size != previous.size:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        return ArchivedDependency(
            current.source,
            previous.objects,
            previous.size,
            previous.sha256,
            "archived_source_unavailable",
            previous.observation,
            current.status,
        )

    async def _capture_checked(self, key: str, source: SourceSession) -> SnapshotManifest:
        try:
            return await self._capture(key, source)
        except (HubError, OSError) as exc:
            code = (
                exc.code.value if isinstance(exc, HubError) else ErrorCode.STORAGE_UNAVAILABLE.value
            )
            try:
                await self.catalog.checked(key, self.clock.now(), code)
            except HubError, OSError:
                self._log("archive_status_unavailable", source_key=key)
            self._log("archive_failed", source_key=key, code=code)
            if isinstance(exc, HubError):
                raise
            raise HubError(ErrorCode.STORAGE_UNAVAILABLE) from exc

    async def _capture(self, key: str, source: SourceSession) -> SnapshotManifest:
        previous_entry = await self.catalog.latest(key)
        previous = await self.manifest(previous_entry.snapshot_id) if previous_entry else None
        if isinstance(previous, RecordManifest):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        refs: list[ObjectRef] = []
        async with self.sources.open(source.source_locator) as reader:
            while raw := await reader.read():
                refs.append(await self._store(raw))
            evidence = await reader.finish(previous.evidence.complete_end if previous else None)
        objects = tuple(refs)
        projection = await self.sources.project(source, self._chunks(objects))
        gaps = list(projection.gaps)
        generation = previous.source_generation if previous else self.ids.new()
        if previous and (
            evidence.observation.file_id != previous.evidence.observation.file_id
            or evidence.observation.size < previous.evidence.observation.size
            or evidence.previous_prefix_sha256 != previous.evidence.complete_sha256
        ):
            generation = self.ids.new()
            gaps.append(ArchiveGap("source_generation_changed_unobserved_interval"))
        dependencies = tuple([await self._dependency(source, d) for d in projection.dependencies])
        if previous and generation == previous.source_generation and previous.dependencies:
            old_projection = await self._projection(previous)
            old_records = {r.ordinal: r.sha256 for r in old_projection.records}
            current_records = {r.ordinal: r.sha256 for r in projection.records}
            old_references = {
                (d.source.record, d.source.pointer, d.source.locator): d
                for d in previous.dependencies
            }
            retained = []
            for dependency in dependencies:
                reference_key = (
                    dependency.source.record,
                    dependency.source.pointer,
                    dependency.source.locator,
                )
                old = old_references.get(reference_key)
                same_record = old_records.get(dependency.source.record) == current_records.get(
                    dependency.source.record
                )
                retained.append(
                    await self._retained_dependency(dependency, old, same_record)
                    if old
                    else dependency
                )
            dependencies = tuple(retained)
        gaps.extend(
            ArchiveGap("dependency_" + d.status, record=d.source.record, blocking=not d.available)
            for d in dependencies
            if d.status != "archived"
        )
        if previous and generation == previous.source_generation:
            old_dependencies = {
                (d.source.record, d.source.pointer): d for d in previous.dependencies
            }
            for dependency in dependencies:
                old = old_dependencies.get((dependency.source.record, dependency.source.pointer))
                if (
                    old
                    and old.available
                    and dependency.available
                    and old.sha256 != dependency.sha256
                ):
                    gaps.append(
                        ArchiveGap(
                            "dependency_changed_since_capture", record=dependency.source.record
                        )
                    )
            # A discontinuity stays visible in every later snapshot of this generation.
            gaps.extend(
                g
                for g in previous.gaps
                if g.code
                in (
                    "source_generation_changed_unobserved_interval",
                    "dependency_changed_since_capture",
                )
                and g not in gaps
            )
        projection_ref = await self._store(self.codec.encode_projection(projection))
        if (
            previous
            and previous.source == source
            and previous.source_generation == generation
            and previous.evidence.sha256 == evidence.sha256
            and previous.projection == projection_ref
            and previous.dependencies == dependencies
            and previous.gaps == tuple(gaps)
        ):
            self._observations[key] = (evidence.observation, self.clock.now())
            try:
                await self.catalog.checked(key, self.clock.now(), None)
            except HubError, OSError:
                self._log("archive_status_unavailable", source_key=key)
            return previous
        manifest = SnapshotManifest(
            self.ids.new(),
            key,
            source,
            generation,
            previous.snapshot_id if previous else None,
            self.clock.now(),
            evidence,
            objects,
            projection_ref,
            dependencies,
            tuple(gaps),
            len(projection.records),
        )
        manifest_ref = await self._store(self.codec.encode_manifest(manifest))
        # Objects and manifest are durable before the one authoritative cursor transaction.
        await self.catalog.commit(
            SnapshotEntry(
                manifest.snapshot_id, key, manifest_ref, manifest.captured_at, evidence.complete_end
            ),
        )
        self._observations[key] = (evidence.observation, self.clock.now())
        self._log(
            "archive_committed",
            source_key=key,
            snapshot_id=manifest.snapshot_id,
            complete_end=evidence.complete_end,
        )
        return manifest

    async def read_session(
        self,
        snapshot_id: str,
        *,
        branch: str = "all",
        cursor: BrowseCursor | None = None,
        limit: int = 20,
    ) -> SessionPage:
        if cursor and (cursor.snapshot_id != snapshot_id or cursor.branch != branch):
            raise HubError(ErrorCode.INVALID_INPUT)
        manifest = await self.manifest(snapshot_id)
        projection = await self._projection(manifest)
        index = cursor.next_index if cursor else 0
        offset = cursor.byte_offset if cursor else 0
        # Shared pure validation of branch, index and page size.
        page_records(snapshot_id, projection, branch, index, limit, manifest.gaps)
        records = branch_records(projection, branch)
        if type(offset) is not int or offset < 0 or (index == len(records) and offset):
            raise HubError(ErrorCode.INVALID_INPUT)
        output: list[SessionRecord] = []
        budget = 65536
        while index < len(records) and len(output) < limit and budget:
            record = records[index]
            size = record.position.end - record.position.start
            if offset >= size:
                raise HubError(ErrorCode.INVALID_INPUT)
            count = min(size - offset, budget)
            body = await self._range(
                manifest.objects,
                ByteRange(record.position.start + offset, record.position.start + offset + count),
            )
            complete = offset + count == size
            output.append(SessionRecord(record, body, offset, complete))
            budget -= count
            if complete:
                index += 1
                offset = 0
            else:
                offset += count
        next_cursor = (
            BrowseCursor(snapshot_id, branch, index, offset) if index < len(records) else None
        )
        return SessionPage(
            snapshot_id,
            manifest.source_key,
            manifest.source_generation,
            branch,
            tuple(output),
            next_cursor,
            len(records),
            tuple(g for g in manifest.gaps if g.record in {r.record.ordinal for r in output}),
            projection.branches[:20],
            summarize_gaps(manifest.gaps),
            len(manifest.gaps),
            len(projection.branches),
        )

    async def _range(self, references: tuple[ObjectRef, ...], span: ByteRange) -> bytes:
        result = bytearray()
        for ref, local in _object_spans(references, span):
            result.extend(await self.objects.read(ref, local))
        if len(result) != span.end - span.start:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        return bytes(result)

    async def read(
        self, pointer: RecordPointer, *, offset: int = 0, limit: int = 65536
    ) -> ReadPage:
        if (
            type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 65536
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        manifest = await self.manifest(pointer.snapshot_id)
        projection = await self._projection(manifest)
        if not 1 <= pointer.ordinal <= len(projection.records):
            raise HubError(ErrorCode.NOT_FOUND)
        record = projection.records[pointer.ordinal - 1]
        if record.sha256 != pointer.sha256:
            raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
        total = record.position.end - record.position.start
        if offset >= total:
            raise HubError(ErrorCode.INVALID_INPUT)
        stop = min(offset + limit, total)
        raw = await self._range(
            manifest.objects,
            ByteRange(record.position.start + offset, record.position.start + stop),
        )
        return ReadPage(pointer, offset, raw, stop if stop < total else None, total)

    async def read_dependency(
        self, snapshot_id: str, index: int, *, offset: int = 0, limit: int = 65536
    ) -> bytes:
        manifest = await self.manifest(snapshot_id)
        if (
            not 0 <= index < len(manifest.dependencies)
            or not 0 <= offset
            or not 1 <= limit <= 65536
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        item = manifest.dependencies[index]
        if not item.available:
            raise HubError(ErrorCode.NOT_FOUND)
        if item.size == 0 and offset == 0:
            return b""
        if offset >= item.size:
            raise HubError(ErrorCode.INVALID_INPUT)
        return await self._range(item.objects, ByteRange(offset, min(offset + limit, item.size)))

    async def verify(self, snapshot_id: str, *, check_source: bool = False) -> Verification:
        manifest = await self.manifest(snapshot_id)
        if isinstance(manifest, RecordManifest):
            await self.record_view(manifest)
            return Verification(
                snapshot_id,
                "integrity_verified",
                "not_compared" if check_source else "not_checked",
                summarize_gaps(manifest.gaps),
                len(manifest.gaps),
                manifest.evidence.coverage_complete
                and not manifest.evidence.limits
                and not any(g.blocking for g in manifest.gaps),
            )
        raw = await self.objects.digest_parts(manifest.objects)
        if raw.sha256 != manifest.evidence.sha256 or raw.size != manifest.evidence.observation.size:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        projection = await self._projection(manifest)
        hashes = await self.objects.digest_ranges(
            manifest.objects, tuple(r.position for r in projection.records)
        )
        # Verify the immutable interpretation's evidence, not today's interpretation of old bytes.
        # Adapter improvements must not falsely report old valid archives as corrupt.
        if hashes != tuple(r.sha256 for r in projection.records):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        for dependency in manifest.dependencies:
            if dependency.available:
                actual = await self.objects.digest_parts(dependency.objects)
                if actual.sha256 != dependency.sha256 or actual.size != dependency.size:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
        source_status = "not_checked"
        if check_source:
            try:
                async with self.sources.open(manifest.source.source_locator) as reader:
                    while await reader.read():
                        pass
                    evidence = await reader.finish(manifest.evidence.observation.size)
                if (
                    evidence.observation.file_id != manifest.evidence.observation.file_id
                    or evidence.previous_prefix_sha256 != manifest.evidence.sha256
                ):
                    source_status = "changed"
                else:
                    source_status = (
                        "grew"
                        if evidence.observation.size > manifest.evidence.observation.size
                        else "same"
                    )
            except HubError:
                source_status = "unavailable_or_unstable"
        return Verification(
            snapshot_id,
            "integrity_verified",
            source_status,
            summarize_gaps(manifest.gaps),
            len(manifest.gaps),
            not any(g.blocking for g in manifest.gaps),
        )

    async def poll(self, *, force: bool = False) -> None:
        await self._complete(self._poll(force))

    async def _poll(self, force: bool) -> None:
        async with self._lock:
            for selected in await self.catalog.selected():
                try:
                    current = await self.sources.observe(selected.source.source_locator)
                    cached = self._observations.get(selected.source_key)
                    if (
                        not force
                        and cached
                        and current == cached[0]
                        and self.clock.now() - cached[1] < 30
                    ):
                        continue
                    refreshed = await self.sources.probe(selected.source.source_locator)
                    if self.sources.source_key(refreshed) != selected.source_key:
                        raise HubError(ErrorCode.SOURCE_UNSTABLE)
                    await self.catalog.select(selected.source_key, refreshed, promote=False)
                    await self._capture_checked(selected.source_key, refreshed)
                except (HubError, OSError) as exc:
                    code = (
                        exc.code.value
                        if isinstance(exc, HubError)
                        else ErrorCode.STORAGE_UNAVAILABLE.value
                    )
                    await self.catalog.checked(selected.source_key, self.clock.now(), code)
                    self._log("archive_poll_failed", source_key=selected.source_key, code=code)

    async def close(self) -> None:
        self._closing = True
        if self._operations:
            await asyncio.gather(*tuple(self._operations), return_exceptions=True)
