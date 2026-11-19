"""Archive contracts: immutable evidence is separate from replaceable browse indexes."""

from dataclasses import dataclass

from .endpoints import ContextSourceIdentity
from .errors import ErrorCode, HubError
from .models import ByteRange, ObjectRef, RecordKind, SourceSession


@dataclass(frozen=True)
class ArchiveGap:
    code: str
    start: int | None = None
    end: int | None = None
    record: int | None = None
    blocking: bool = True


@dataclass(frozen=True)
class ContentPart:
    kind: RecordKind
    pointer: str  # JSON pointer within the immutable raw record, never an instruction.
    call_id: str | None = None


@dataclass(frozen=True)
class Dependency:
    record: int
    pointer: str
    locator: str
    session_id: str | None = None


@dataclass(frozen=True)
class RecordInfo:
    ordinal: int  # archive line ordinal, not a logical conversation sequence
    position: ByteRange
    sha256: str
    native_id: str | None
    parent_id: str | None
    sidechain: bool
    parts: tuple[ContentPart, ...]
    timestamp: str | None = None
    version: str | None = None
    issues: tuple[str, ...] = ()
    native_session_id: str | None = None
    message_id: str | None = None
    message_role: str | None = None
    parent_relation: str = "parent"


@dataclass(frozen=True)
class BranchView:
    branch_id: str
    records: tuple[int, ...]
    status: str  # candidate/sidechain/archive_order; never inferred active from the last line


@dataclass(frozen=True)
class Projection:
    records: tuple[RecordInfo, ...]
    branches: tuple[BranchView, ...]
    dependencies: tuple[Dependency, ...]
    gaps: tuple[ArchiveGap, ...]
    versions: tuple[str, ...]
    parser_version: int = 5
    format_version: int = 2


@dataclass(frozen=True)
class FileObservation:
    file_id: str
    size: int
    modified_ns: int


@dataclass(frozen=True)
class ReadEvidence:
    observation: FileObservation
    complete_end: int
    sha256: str
    complete_sha256: str
    previous_prefix_sha256: str | None


@dataclass(frozen=True)
class ArchivedDependency:
    source: Dependency
    objects: tuple[ObjectRef, ...]
    size: int
    sha256: str | None
    status: str
    observation: FileObservation | None = None
    source_error: str | None = None

    @property
    def available(self) -> bool:
        return self.status in ("archived", "archived_source_unavailable")


@dataclass(frozen=True)
class SnapshotManifest:
    snapshot_id: str
    source_key: str
    source: SourceSession
    source_generation: str
    previous_snapshot: str | None
    captured_at: float
    evidence: ReadEvidence
    objects: tuple[ObjectRef, ...]
    projection: ObjectRef
    dependencies: tuple[ArchivedDependency, ...]
    gaps: tuple[ArchiveGap, ...]
    record_count: int
    format_version: int = 2


@dataclass(frozen=True)
class SnapshotEntry:
    snapshot_id: str
    source_key: str
    manifest: ObjectRef
    captured_at: float
    complete_end: int
    record_source: ContextSourceIdentity | None = None


@dataclass(frozen=True)
class SelectedSource:
    source_key: str
    source: SourceSession
    latest: str | None = None
    last_checked: float | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class DiscoveryIssue:
    locator: str
    code: str


@dataclass(frozen=True)
class Discovery:
    sessions: tuple[SourceSession, ...]
    issues: tuple[DiscoveryIssue, ...]


@dataclass(frozen=True)
class RecordPointer:
    snapshot_id: str
    ordinal: int
    sha256: str


@dataclass(frozen=True)
class BrowseCursor:
    snapshot_id: str
    branch: str
    next_index: int
    byte_offset: int = 0


@dataclass(frozen=True)
class BrowsePage:
    snapshot_id: str
    branch: str
    records: tuple[RecordInfo, ...]
    next_cursor: BrowseCursor | None
    total: int
    gaps: tuple[ArchiveGap, ...]
    branches: tuple[BranchView, ...]


@dataclass(frozen=True)
class GapSummary:
    code: str
    count: int
    blocking_count: int


@dataclass(frozen=True)
class MetadataPage[T]:
    snapshot_id: str
    items: tuple[T, ...]
    start: int
    total: int
    next_start: int | None


@dataclass(frozen=True)
class BranchSummary:
    branch_id: str
    record_count: int
    status: str


def summarize_gaps(gaps: tuple[ArchiveGap, ...]) -> tuple[GapSummary, ...]:
    counts: dict[str, tuple[int, int]] = {}
    for gap in gaps:
        total, blocking = counts.get(gap.code, (0, 0))
        counts[gap.code] = (total + 1, blocking + int(gap.blocking))
    return tuple(GapSummary(code, *counts[code]) for code in sorted(counts))


def metadata_page[T](
    snapshot_id: str, items: tuple[T, ...], start: int, limit: int
) -> MetadataPage[T]:
    if (
        type(start) is not int
        or not 0 <= start <= len(items)
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise HubError(ErrorCode.INVALID_INPUT)
    end = min(start + limit, len(items))
    return MetadataPage(
        snapshot_id, items[start:end], start, len(items), end if end < len(items) else None
    )


def branch_records(projection: Projection, branch: str) -> tuple[RecordInfo, ...]:
    if branch == "all":
        return projection.records
    match = next((b for b in projection.branches if b.branch_id == branch), None)
    if match is None:
        raise HubError(ErrorCode.AMBIGUOUS_BRANCH)
    selected = set(match.records)
    return tuple(r for r in projection.records if r.ordinal in selected)


def page_records(
    snapshot_id: str,
    projection: Projection,
    branch: str,
    index: int,
    limit: int,
    gaps: tuple[ArchiveGap, ...],
) -> BrowsePage:
    if type(index) is not int or index < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise HubError(ErrorCode.INVALID_INPUT)
    records = branch_records(projection, branch)
    if index > len(records):
        raise HubError(ErrorCode.INVALID_INPUT)
    stop = min(index + limit, len(records))
    cursor = BrowseCursor(snapshot_id, branch, stop) if stop < len(records) else None
    return BrowsePage(
        snapshot_id, branch, records[index:stop], cursor, len(records), gaps, projection.branches
    )
