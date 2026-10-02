from dataclasses import dataclass
from enum import StrEnum
from typing import NewType

from .errors import ErrorCode, HubError

ProjectKey = NewType("ProjectKey", str)
SnapshotId = NewType("SnapshotId", str)
OriginId = NewType("OriginId", str)
LogicalId = NewType("LogicalId", str)
DeliveryId = NewType("DeliveryId", str)
RequestId = NewType("RequestId", str)
SourceByteOffset = NewType("SourceByteOffset", int)
LogicalPosition = NewType("LogicalPosition", int)
ConfirmedByteOffset = NewType("ConfirmedByteOffset", int)


@dataclass(frozen=True, order=True)
class ByteRange:
    start: int
    end: int

    def __post_init__(self) -> None:
        if type(self.start) is not int or type(self.end) is not int:
            raise HubError(ErrorCode.INVALID_INPUT)
        if not 0 <= self.start < self.end:
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class NativeIdentity:
    endpoint: str
    session_id: str
    branch: str = "main"
    generation: int = 0

    def __post_init__(self) -> None:
        if any(
            not value or len(value) > 512 for value in (self.endpoint, self.session_id, self.branch)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        if type(self.generation) is not int or self.generation < 0:
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ObjectRef:
    sha256: str
    size: int

    def __post_init__(self) -> None:
        if len(self.sha256) != 64 or any(c not in "0123456789abcdef" for c in self.sha256):
            raise HubError(ErrorCode.INVALID_INPUT)
        if type(self.size) is not int or self.size < 0:
            raise HubError(ErrorCode.INVALID_INPUT)


class RecordKind(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    THINKING = "thinking"
    CONFIGURATION = "configuration"
    COMPACTION = "compaction"
    BLOCKED_INPUT = "blocked_input"
    METADATA = "metadata"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SourceSession:
    identity: NativeIdentity
    project: ProjectKey
    title: str | None
    source_locator: str
    source_format: str


@dataclass(frozen=True)
class ArchiveSnapshot:
    snapshot_id: SnapshotId
    source: NativeIdentity
    source_generation: str
    captured_end: SourceByteOffset
    complete_end: SourceByteOffset
    captured_at: float
    objects: tuple[ObjectRef, ...]
    gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not 0 <= self.complete_end <= self.captured_end:
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class OriginRecord:
    origin_id: OriginId
    snapshot_id: SnapshotId
    position: ByteRange
    content: ObjectRef
    kind: RecordKind
    native_id: str | None = None
    parent_origin: OriginId | None = None


@dataclass(frozen=True)
class LogicalSegment:
    snapshot_id: SnapshotId
    origin_ids: tuple[OriginId, ...]
    start: LogicalPosition


@dataclass(frozen=True)
class LogicalConversation:
    logical_id: LogicalId
    revision: int
    segments: tuple[LogicalSegment, ...]


class BaselineMode(StrEnum):
    FULL_TO_NEW_TARGET = "full_to_new_target"
    FROM_BOUNDARIES = "from_boundaries"


@dataclass(frozen=True)
class PairingBaseline:
    mode: BaselineMode
    left: NativeIdentity
    right: NativeIdentity
    left_snapshot: SnapshotId
    left_boundary: SourceByteOffset
    right_snapshot: SnapshotId
    right_boundary: SourceByteOffset
    decision_id: RequestId


class DeliveryStatus(StrEnum):
    PREPARED = "prepared"
    WAITING_USER = "waiting_user"
    OFFERED = "offered"
    RECEIVING = "receiving"
    PARTIAL = "partial"
    CONFIRMED = "confirmed"
    REFERENCE_COMPLETE = "reference_complete"
    UNKNOWN = "delivery_unknown"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class DeliveryBatch:
    delivery_id: DeliveryId
    target: NativeIdentity
    logical_id: LogicalId
    logical_revision: int
    snapshots: tuple[SnapshotId, ...]
    origins: tuple[OriginId, ...]
    body: ObjectRef
    transform_version: int


class EvidenceKind(StrEnum):
    NATIVE_TOOL_RESULT = "native_tool_result"
    OBSERVED_REQUEST = "observed_request"
    REFERENCE_ACCESSIBLE = "reference_accessible"
    AGENT_CLAIM = "agent_claim"


@dataclass(frozen=True)
class Receipt:
    delivery_id: DeliveryId
    target: NativeIdentity
    tool_call_id: str
    evidence_locator: str
    body_range: ByteRange
    body_sha256: str
    kind: EvidenceKind


@dataclass(frozen=True)
class Coverage:
    body_received: tuple[ByteRange, ...] = ()
    reference_available: tuple[ByteRange, ...] = ()
    current_window_known: bool = False
    confirmed_through: ConfirmedByteOffset = ConfirmedByteOffset(0)


class RequestState(StrEnum):
    PENDING = "pending"
    DECIDED = "decided"


@dataclass(frozen=True)
class ReviewRequest:
    request_id: RequestId
    project: ProjectKey
    title: str
    detail: str
    subjects: tuple[NativeIdentity, ...]
    created_at: float
    revision: int = 1
    state: RequestState = RequestState.PENDING
    choice: str | None = None
    decided_at: float | None = None


@dataclass(frozen=True)
class UserDecision:
    request_id: RequestId
    displayed_revision: int
    choice: str
    decided_at: float
    channel: str = "panel"
