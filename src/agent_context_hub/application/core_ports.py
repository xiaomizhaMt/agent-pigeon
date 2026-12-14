"""Shared archive and runtime interfaces, with no synchronization state."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import Protocol, overload

from agent_context_hub.domain.archive import (
    Discovery,
    FileObservation,
    Projection,
    ReadEvidence,
    SelectedSource,
    SnapshotEntry,
    SnapshotManifest,
)
from agent_context_hub.domain.endpoints import ContextSourceIdentity
from agent_context_hub.domain.models import ByteRange, ObjectRef, SourceSession
from agent_context_hub.domain.record_snapshots import PreparedSnapshot, RecordManifest, RecordView
from agent_context_hub.domain.record_sources import (
    CapturedRecord,
    CaptureScope,
    ListedRecordSource,
    RecordSource,
)
from agent_context_hub.domain.source_catalog import ArchiveSourceInfo


class FileSourceReader(Protocol):
    observation: FileObservation

    async def read(self) -> bytes: ...

    async def finish(self, previous_end: int | None = None) -> ReadEvidence: ...


class RecordSourceReader(Protocol):
    """One selected, consistently read view. The provider owns its native cursor."""

    @property
    def source(self) -> RecordSource: ...

    @property
    def scope(self) -> CaptureScope: ...

    def records(self) -> AsyncIterator[CapturedRecord]: ...


type SourceReader = FileSourceReader | RecordSourceReader


class RecordProvider(Protocol):
    async def list_sources(self, limit: int) -> tuple[ListedRecordSource, ...]:
        """Return complete metadata within the bound, or report a bounded discovery error."""
        ...

    def accepts_id(self, native_id: str) -> bool: ...

    def open(self, native_id: str) -> AbstractAsyncContextManager[RecordSourceReader]: ...


class SourcePort(Protocol):
    async def list_sessions(self, roots: tuple[str, ...] = ()) -> Discovery: ...

    async def probe(self, locator: str) -> SourceSession: ...

    @overload
    def open(self, locator: str) -> AbstractAsyncContextManager[FileSourceReader]: ...

    @overload
    def open(
        self, locator: ContextSourceIdentity
    ) -> AbstractAsyncContextManager[RecordSourceReader]: ...

    async def observe(self, locator: str) -> FileObservation: ...

    async def project(self, source: SourceSession, chunks: AsyncIterator[bytes]) -> Projection: ...

    def source_key(self, source: SourceSession) -> str: ...

    def tool_starts_turn(self, source: SourceSession, raw: bytes) -> bool: ...

    def dependency_path(
        self, source: SourceSession, locator: str, session_id: str | None = None
    ) -> str: ...


class ArchiveCatalogPort(Protocol):
    async def select(
        self, source_key: str, source: SourceSession, *, promote: bool = True
    ) -> None: ...

    async def selected(self) -> tuple[SelectedSource, ...]: ...

    async def sources(self) -> tuple[ArchiveSourceInfo, ...]: ...

    async def latest(self, source_key: str) -> SnapshotEntry | None: ...

    async def latest_record_id(self, source_key: str) -> str | None: ...

    async def get_snapshot(self, snapshot_id: str) -> SnapshotEntry: ...

    async def commit(self, entry: SnapshotEntry) -> None: ...

    async def commit_records(
        self, source: RecordSource, entry: SnapshotEntry, previous_snapshot: str | None
    ) -> None: ...

    async def checked(self, source_key: str, at: float, error: str | None) -> None: ...

    async def indexed(self, snapshot_id: str) -> Projection | None: ...


class ArchivePort(Protocol):
    async def put(self, body: bytes) -> ObjectRef: ...

    async def read(self, reference: ObjectRef, byte_range: ByteRange | None = None) -> bytes: ...

    def digest(self, body: bytes) -> str: ...

    async def digest_parts(self, references: tuple[ObjectRef, ...]) -> ObjectRef: ...

    async def digest_ranges(
        self, references: tuple[ObjectRef, ...], spans: tuple[ByteRange, ...]
    ) -> tuple[str, ...]: ...


class RecordFormatPort(Protocol):
    def source_key(self, identity: ContextSourceIdentity) -> str: ...

    async def prepare(
        self,
        reader: RecordSourceReader,
        identity: ContextSourceIdentity,
        snapshot_id: str,
        generation: str,
        previous: str | None,
        captured_at: float,
    ) -> PreparedSnapshot: ...

    async def view(self, manifest: RecordManifest, store: ArchivePort) -> RecordView: ...


class ArchiveCodecPort(Protocol):
    @property
    def records(self) -> RecordFormatPort: ...

    def encode_manifest(self, value: SnapshotManifest | RecordManifest) -> bytes: ...

    def decode_manifest(self, raw: bytes) -> SnapshotManifest | RecordManifest: ...

    def encode_projection(self, value: Projection) -> bytes: ...

    def decode_projection(self, raw: bytes) -> Projection: ...


class Clock(Protocol):
    def now(self) -> float: ...


class Identifiers(Protocol):
    def new(self) -> str: ...


class Diagnostics(Protocol):
    def record(self, event: str, **identifiers: str | int) -> None: ...
