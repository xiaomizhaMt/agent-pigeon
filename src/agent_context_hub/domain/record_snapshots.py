"""Version three archive manifests and bounded projection indexes."""

from dataclasses import dataclass
from typing import Literal

from .archive import ArchiveGap, Projection, RecordInfo
from .models import ByteRange, ObjectRef
from .record_sources import (
    MAX_CHUNK_RECORDS,
    MAX_CODES,
    MAX_INDEX,
    MAX_INDEX_TOTAL,
    MAX_MATERIALIZED,
    MAX_RECORDS,
    MAX_ROW,
    CaptureScope,
    RecordSource,
    Role,
    bound,
    codes,
    optional,
    require,
    token,
)


@dataclass(frozen=True)
class RecordEvidence(CaptureScope):
    first_position: str | None
    last_position: str | None
    materialized_size: int
    materialized_sha256: str
    record_set_sha256: str
    kind: Literal["record_snapshot"]
    evidence_version: Literal[1]

    def __post_init__(self) -> None:
        super().__post_init__()
        require(
            self.kind == "record_snapshot"
            and type(self.evidence_version) is int
            and self.evidence_version == 1
        )
        optional(self.first_position, 512)
        optional(self.last_position, 512)
        bound(0 <= self.materialized_size <= MAX_MATERIALIZED)
        ObjectRef(self.materialized_sha256, self.materialized_size)
        ObjectRef(self.record_set_sha256, 0)


@dataclass(frozen=True)
class RecordManifest:
    format_version: Literal[3]
    snapshot_id: str
    source_key: str
    source: RecordSource
    source_generation: str
    previous_snapshot: str | None
    captured_at: float
    evidence: RecordEvidence
    objects: tuple[ObjectRef, ...]
    projection: ObjectRef
    dependencies: tuple[()]
    gaps: tuple[ArchiveGap, ...]
    record_count: int

    def __post_init__(self) -> None:
        require(type(self.format_version) is int and self.format_version == 3)
        token(self.snapshot_id, 128)
        token(self.source_generation, 128)
        optional(self.previous_snapshot, 128)
        require(0 <= self.captured_at < 1e12)
        ObjectRef(self.source_key, 0)
        bound(0 <= self.record_count <= MAX_RECORDS and len(self.gaps) <= MAX_CODES)
        bound(0 < self.projection.size <= MAX_INDEX)
        require(not self.dependencies)
        require(self.previous_snapshot != self.snapshot_id)
        # Byte stream blocks are fixed at 1 MiB except for the last block.
        bound(len(self.objects) <= (MAX_MATERIALIZED + MAX_ROW - 1) // MAX_ROW)
        require(all(r.size == MAX_ROW for r in self.objects[:-1]))
        require(not self.objects or 0 < self.objects[-1].size <= MAX_ROW)
        require(sum(r.size for r in self.objects) == self.evidence.materialized_size)
        empty = self.record_count == 0
        require(empty == (self.evidence.materialized_size == 0))
        require(empty == (self.evidence.first_position is None))
        require(empty == (self.evidence.last_position is None))
        for gap in self.gaps:
            codes((gap.code,))
            require(gap.record is not None or gap.start is not None)
            require(gap.record is None or 1 <= gap.record <= self.record_count)
            require((gap.start is None) == (gap.end is None))
            if gap.start is not None and gap.end is not None:
                require(0 <= gap.start < gap.end <= self.evidence.materialized_size)
            require(not (gap.blocking and self.evidence.coverage_complete))


@dataclass(frozen=True)
class IndexedRecord:
    ordinal: int
    position: ByteRange
    sha256: str
    native_position: str
    native_id: str | None
    revision: str | None
    role: Role
    precision: Literal["exact", "coarse"]
    native_type: str | None
    timestamp: str | None
    issues: tuple[str, ...]

    def __post_init__(self) -> None:
        require(1 <= self.ordinal <= MAX_RECORDS)
        token(self.native_position, 512)
        optional(self.native_id, 512)
        optional(self.revision, 128)
        optional(self.native_type, 128)
        optional(self.timestamp, 128)
        require(self.precision in ("exact", "coarse"))
        require(self.role in ("user", "agent", "other", "unknown"))
        codes(self.issues)
        bound(self.position.end - self.position.start <= MAX_ROW)
        ObjectRef(self.sha256, self.position.end - self.position.start)


@dataclass(frozen=True, kw_only=True)
class MaterializedRecordInfo(RecordInfo):
    """Extra metadata on a neutral row, including unknown/other records."""

    native_position: str
    native_type: str | None
    precision: Literal["exact", "coarse"]


@dataclass(frozen=True)
class IndexBlock:
    format_version: Literal[3]
    first_ordinal: int
    records: tuple[IndexedRecord, ...]

    def __post_init__(self) -> None:
        bound(0 < len(self.records) <= MAX_CHUNK_RECORDS)
        require(self.first_ordinal == self.records[0].ordinal)


@dataclass(frozen=True)
class BlockRange:
    ref: ObjectRef
    first_ordinal: int
    last_ordinal: int
    start: int
    end: int


@dataclass(frozen=True)
class RecordIndex:
    format_version: Literal[3]
    layout: Literal["chunked/1"]
    reader_version: int
    record_count: int
    materialized_size: int
    chunks: tuple[BlockRange, ...]
    gaps: tuple[ArchiveGap, ...]
    versions: tuple[str, ...]

    def __post_init__(self) -> None:
        bound(0 <= self.record_count <= MAX_RECORDS and len(self.chunks) <= self.record_count)
        bound(0 <= self.materialized_size <= MAX_MATERIALIZED and len(self.gaps) <= MAX_CODES)
        bound(len(self.versions) <= MAX_CODES)
        for version in self.versions:
            token(version, 128)
        ordinal, offset = 1, 0
        for block in self.chunks:
            require(block.first_ordinal == ordinal and block.start == offset)
            require(1 <= block.last_ordinal - ordinal + 1 <= MAX_CHUNK_RECORDS)
            require(block.end > offset)
            bound(0 < block.ref.size <= MAX_INDEX)
            ordinal, offset = block.last_ordinal + 1, block.end
        require(ordinal == self.record_count + 1 and offset == self.materialized_size)
        bound(sum(block.ref.size for block in self.chunks) <= MAX_INDEX_TOTAL)


@dataclass(frozen=True)
class StagedObject:
    reference: ObjectRef
    data: bytes


@dataclass(frozen=True)
class PreparedSnapshot:
    manifest: RecordManifest
    objects: tuple[StagedObject, ...]
    manifest_object: StagedObject


@dataclass(frozen=True)
class RecordView:
    projection: Projection
    lines: tuple[bytes, ...]
    # Zero-based positions with no displayable text, computed during verification.
    empty_positions: frozenset[int]
