"""Read-only search and pack contracts; none of these are delivery receipts."""

from dataclasses import dataclass

from .archive import RecordPointer
from .models import RecordKind

ORDINARY_KINDS = (
    RecordKind.USER,
    RecordKind.ASSISTANT,
    RecordKind.TOOL_CALL,
    RecordKind.TOOL_RESULT,
)


@dataclass(frozen=True)
class SearchCursor:
    snapshot_id: str
    branch: str
    query_sha256: str
    record_index: int
    match_index: int = 0


@dataclass(frozen=True)
class SearchHit:
    evidence: RecordPointer
    field: str
    character_start: int
    character_end: int
    excerpt: str
    excerpt_start: int


@dataclass(frozen=True)
class SearchPage:
    snapshot_id: str
    branch: str
    hits: tuple[SearchHit, ...]
    next_cursor: SearchCursor | None
    scanned_records: int
    total_records: int
    complete: bool
    scope: str = "ordinary_native_string_values"








