from dataclasses import dataclass
from enum import StrEnum
from typing import NewType

from .errors import ErrorCode, HubError

ProjectKey = NewType("ProjectKey", str)
RequestId = NewType("RequestId", str)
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
    # IDs observed in first-occurrence order, not an automatically accepted logical lineage.
    session_ids: tuple[str, ...] = ()




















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


