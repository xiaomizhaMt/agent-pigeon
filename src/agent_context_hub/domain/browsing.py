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


@dataclass(frozen=True)
class ExistingNote:
    text: str
    evidence: tuple[RecordPointer, ...]


@dataclass(frozen=True)
class CoverageRun:
    first: int
    last: int


@dataclass(frozen=True)
class PackCoverage:
    counted_kinds: tuple[str, ...]
    total_records: int
    referenced_records: int
    unreferenced: tuple[CoverageRun, ...]


def coverage(ordinals: tuple[int, ...], referenced: frozenset[int]) -> PackCoverage:
    runs: list[CoverageRun] = []
    for ordinal in ordinals:
        if ordinal in referenced:
            continue
        if runs and runs[-1].last + 1 == ordinal:
            runs[-1] = CoverageRun(runs[-1].first, ordinal)
        else:
            runs.append(CoverageRun(ordinal, ordinal))
    return PackCoverage(
        tuple(k.value for k in ORDINARY_KINDS),
        len(ordinals),
        len(set(ordinals) & referenced),
        tuple(runs),
    )
