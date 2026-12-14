"""Persisted source identity and neutral records for bounded record snapshots."""

from dataclasses import dataclass
from typing import Literal

from .endpoints import ContextSourceIdentity, bounded_text, endpoint_name
from .errors import ErrorCode, HubError

MIB = 1024 * 1024
MAX_ROW = MIB
MAX_INDEX = MIB
MAX_RECORDS = 20_000
MAX_CHUNK_RECORDS = 512
MAX_MATERIALIZED = 64 * MIB
MAX_INDEX_TOTAL = 32 * MIB
MAX_CODES = 1024
MAX_PARTS = 1024
MAX_TOTAL_PARTS = 65_536

type Role = Literal["user", "agent", "other", "unknown"]
type Representation = Literal["rendered_records", "derived_text_index"]


def require(condition: bool) -> None:
    if not condition:
        raise HubError(ErrorCode.STORAGE_CORRUPT)


def bound(condition: bool) -> None:
    if not condition:
        raise HubError(ErrorCode.SNAPSHOT_LIMIT)


def token(value: str, limit: int) -> None:
    require(bounded_text(value, limit))


def optional(value: str | None, limit: int) -> None:
    if value is not None:
        token(value, limit)


def codes(values: tuple[str, ...]) -> None:
    bound(len(values) <= MAX_CODES)
    for value in values:
        token(value, 64)
        require(all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in value))
    require(len(set(values)) == len(values))


@dataclass(frozen=True)
class ListedRecordSource:
    """A discovery entry. Display labels are independent of the registered provider identity."""

    native_id: str
    title: str | None = None
    project: str | None = None
    last_activity: float | None = None

    def __post_init__(self) -> None:
        token(self.native_id, 512)
        optional(self.title, 1024)
        optional(self.project, 4096)
        if self.last_activity is not None:
            require(type(self.last_activity) in (int, float) and 0 <= self.last_activity < 1e12)


@dataclass(frozen=True)
class RecordSource:
    provider: str
    native_id: str
    locator: str
    title: str | None
    project: str | None
    storage_format: str
    storage_version: str
    reader_version: int

    def __post_init__(self) -> None:
        require(endpoint_name(self.provider))
        token(self.native_id, 512)
        token(self.locator, 4096)
        optional(self.title, 1024)
        optional(self.project, 4096)
        token(self.storage_format, 64)
        token(self.storage_version, 128)
        require(type(self.reader_version) is int and 1 <= self.reader_version <= 2**31 - 1)

    @property
    def identity(self) -> ContextSourceIdentity:
        return ContextSourceIdentity(self.provider, self.native_id)

    @property
    def source_format(self) -> str:
        return self.storage_format

    @property
    def session_ids(self) -> tuple[str, ...]:
        return (self.native_id,)


@dataclass(frozen=True)
class TextPart:
    label: Literal["user", "agent", "other"]
    text: str

    def __post_init__(self) -> None:
        require(self.label in ("user", "agent", "other") and isinstance(self.text, str))
        bound(len(self.text) <= MAX_ROW)


@dataclass(frozen=True)
class NativePosition:
    position: str
    id: str | None
    type: str | None
    revision: str | None
    span: tuple[str, str] | None = None

    def __post_init__(self) -> None:
        token(self.position, 512)
        optional(self.id, 512)
        optional(self.type, 128)
        optional(self.revision, 128)
        if self.span is not None:
            require(len(self.span) == 2)
            for point in self.span:
                token(point, 512)


@dataclass(frozen=True)
class NeutralLine:
    role: Role
    parts: tuple[TextPart, ...]
    native: NativePosition
    flags: tuple[str, ...]
    v: Literal[1] = 1

    def __post_init__(self) -> None:
        require(
            self.role in ("user", "agent", "other", "unknown")
            and type(self.v) is int
            and self.v == 1
        )
        codes(self.flags)
        bound(len(self.parts) <= MAX_PARTS)
        bound(sum(len(p.text) for p in self.parts) <= MAX_ROW)


@dataclass(frozen=True)
class CapturedRecord:
    line: NeutralLine
    precision: Literal["exact", "coarse"]
    timestamp: str | None
    issues: tuple[str, ...]

    def __post_init__(self) -> None:
        require(self.precision in ("exact", "coarse"))
        optional(self.timestamp, 128)
        codes(self.issues)


@dataclass(frozen=True)
class CaptureScope:
    snapshot_token: str
    representation: Representation
    selection_unit: str
    coverage_complete: bool
    limits: tuple[str, ...]

    def __post_init__(self) -> None:
        token(self.snapshot_token, 256)
        require(self.representation in ("rendered_records", "derived_text_index"))
        token(self.selection_unit, 64)
        require(type(self.coverage_complete) is bool)
        codes(self.limits)
