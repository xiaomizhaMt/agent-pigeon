from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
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
from agent_context_hub.domain.gating import GateProject, GateSnapshot
from agent_context_hub.domain.legacy import LegacyBinding
from agent_context_hub.domain.models import (
    ByteRange,
    NativeIdentity,
    ObjectRef,
    Receipt,
    RequestId,
    ReviewRequest,
    SourceSession,
    UserDecision,
)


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
    async def select(self, source_key: str, source: SourceSession) -> None: ...

    async def selected(self) -> tuple[SelectedSource, ...]: ...

    async def latest(self, source_key: str) -> SnapshotEntry | None: ...

    async def get_snapshot(self, snapshot_id: str) -> SnapshotEntry: ...

    async def commit(self, entry: SnapshotEntry, projection: Projection) -> None: ...

    async def checked(self, source_key: str, at: float, error: str | None) -> None: ...

    async def indexed(self, snapshot_id: str) -> Projection | None: ...

    async def index(self, snapshot_id: str, projection: Projection) -> None: ...


@dataclass(frozen=True)
class TargetCapabilities:
    identity: NativeIdentity
    notices_supported: bool
    body_evidence_supported: bool


class TargetPort(Protocol):
    async def probe(self, identity: NativeIdentity) -> TargetCapabilities: ...

    async def receipts(self, identity: NativeIdentity) -> tuple[Receipt, ...]: ...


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


@dataclass(frozen=True)
class StateView:
    store_id: str
    generation: int
    requests: tuple[ReviewRequest, ...]
    projects: tuple[GateProject, ...]
    legacy_bindings: tuple[LegacyBinding, ...] = ()


class StatePort(Protocol):
    async def open(self) -> None: ...

    async def view(self) -> StateView: ...

    async def create_request(self, request: ReviewRequest, generation: int) -> None: ...

    async def decide(self, decision: UserDecision, generation: int) -> ReviewRequest: ...

    async def get_request(self, request_id: RequestId) -> ReviewRequest: ...

    async def close(self) -> None: ...


class GateIndexPort(Protocol):
    async def publish(self, snapshot: GateSnapshot) -> None: ...


class Clock(Protocol):
    def now(self) -> float: ...


class Identifiers(Protocol):
    def new(self) -> str: ...


class Diagnostics(Protocol):
    def record(self, event: str, **identifiers: str | int) -> None: ...
