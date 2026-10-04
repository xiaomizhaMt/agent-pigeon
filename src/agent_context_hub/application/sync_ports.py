from typing import Protocol

from agent_context_hub.domain.archive import Projection, RecordInfo, SnapshotManifest
from agent_context_hub.domain.models import ByteRange, NativeIdentity, ObjectRef
from agent_context_hub.domain.sync import (
    CapacityObservation,
    Chunk,
    Delivery,
    NativeReceipt,
    Pair,
    SourceView,
    SyncDecision,
)


class SyncCatalog(Protocol):
    async def pairs(self) -> tuple[Pair, ...]: ...
    async def pair(self, pair_id: str) -> Pair: ...
    async def deliveries(self, pair_id: str) -> tuple[Delivery, ...]: ...
    async def delivery(self, delivery_id: str) -> Delivery: ...
    async def receipts(self, pair_id: str) -> tuple[NativeReceipt, ...]: ...
    async def save(
        self,
        pair: Pair,
        expected_pair: int | None,
        *,
        delivery: Delivery | None = None,
        expected_delivery: int | None = None,
        receipts: tuple[NativeReceipt, ...] = (),
        decision: SyncDecision | None = None,
    ) -> None: ...
    async def recover(self) -> None: ...


class SyncCodec(Protocol):
    def render(
        self,
        manifest: SnapshotManifest,
        projection: Projection,
        records: tuple[tuple[RecordInfo, bytes], ...],
        branch: str,
        copies: frozenset[str],
        controls: frozenset[str] = frozenset(),
        bridge_controls: frozenset[str] = frozenset(),
        read_copies: frozenset[str] = frozenset(),
    ) -> tuple[SourceView, tuple[bytes, ...]]: ...
    def body(
        self, items: tuple[tuple[str, str, bytes], ...]
    ) -> tuple[bytes, tuple[ByteRange, ...]]: ...
    def split(
        self, body: bytes, delivery_id: str, target: NativeIdentity
    ) -> tuple[tuple[ByteRange, bytes], ...]: ...
    def envelope(
        self, delivery_id: str, target: object, span: ByteRange, reference: ObjectRef, body: bytes
    ) -> bytes: ...


class ReceiptReader(Protocol):
    def extract(
        self,
        delivery: Delivery,
        manifest: SnapshotManifest,
        records: tuple[tuple[RecordInfo, bytes], ...],
        expected: tuple[bytes, ...],
    ) -> tuple[NativeReceipt, ...]: ...


class DeliveryFiles(Protocol):
    async def publish(
        self,
        delivery_id: str,
        index: int,
        span: ByteRange,
        body: ObjectRef,
        envelope: ObjectRef,
        raw: bytes,
    ) -> Chunk: ...
    async def verify(self, chunk: Chunk) -> None: ...


class CapacityPort(Protocol):
    async def observe(
        self, target: NativeIdentity, snapshot: str, body: bytes
    ) -> CapacityObservation | None: ...
