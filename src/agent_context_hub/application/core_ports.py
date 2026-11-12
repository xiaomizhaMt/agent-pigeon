"""Shared archive and runtime interfaces, with no synchronization state."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from agent_context_hub.domain.archive import (
    Discovery,
    FileObservation,
    Projection,
    ReadEvidence,
    SelectedSource,
    SnapshotEntry,
    SnapshotManifest,
)
from agent_context_hub.domain.models import ByteRange, ObjectRef, SourceSession
from agent_context_hub.domain.source_catalog import ArchiveSourceInfo


class SourceReader(Protocol):
    observation: FileObservation

    async def read(self) -> bytes: ...

    async def finish(self, previous_end: int | None = None) -> ReadEvidence: ...


class SourcePort(Protocol):
    async def list_sessions(self, roots: tuple[str, ...] = ()) -> Discovery: ...

    async def probe(self, locator: str) -> SourceSession: ...

    def open(self, locator: str) -> AbstractAsyncContextManager[SourceReader]: ...

    async def observe(self, locator: str) -> FileObservation: ...

    async def project(self, source: SourceSession, chunks: AsyncIterator[bytes]) -> Projection: ...

    def source_key(self, source: SourceSession) -> str: ...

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

    async def get_snapshot(self, snapshot_id: str) -> SnapshotEntry: ...

    async def commit(self, entry: SnapshotEntry) -> None: ...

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


class ArchiveCodecPort(Protocol):
    def encode_manifest(self, value: SnapshotManifest) -> bytes: ...

    def decode_manifest(self, raw: bytes) -> SnapshotManifest: ...

    def encode_projection(self, value: Projection) -> bytes: ...

    def decode_projection(self, raw: bytes) -> Projection: ...


class Clock(Protocol):
    def now(self) -> float: ...


class Identifiers(Protocol):
    def new(self) -> str: ...


class Diagnostics(Protocol):
    def record(self, event: str, **identifiers: str | int) -> None: ...
