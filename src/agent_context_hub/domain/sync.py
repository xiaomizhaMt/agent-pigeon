"""Sync state and rules. Native formats, persistence and transport stay outside this module."""

from dataclasses import dataclass

from .archive import RecordPointer
from .errors import ErrorCode, HubError
from .intervals import advance_confirmed_prefix
from .models import ByteRange, ConfirmedByteOffset, NativeIdentity, ObjectRef, ProjectKey
from .projects import ClientProject


@dataclass(frozen=True)
class Anchor:
    ordinal: int
    sha256: str


@dataclass(frozen=True)
class WorkItem:
    origin: str
    snapshot: str
    ordinal: int
    pointer: str
    kind: str
    body: ObjectRef
    source_span: ByteRange


@dataclass(frozen=True)
class Exclusion:
    snapshot: str
    ordinal: int
    pointer: str
    reason: str






@dataclass(frozen=True)
class BoundSource:
    source_key: str
    identity: NativeIdentity
    generation: str
    snapshot: str
    branch: str
    anchors: tuple[Anchor, ...]
    seen: tuple[str, ...]
    known: tuple[str, ...]
    baseline_end: int
    workdir: ProjectKey
    workspace_key: str | None = None
    scope_key: ProjectKey | None = None
    active_boundary: int | None = None
    carried_known: tuple[str, ...] = ()
    carried_from: str | None = None

    @property
    def lock_key(self) -> ProjectKey:
        return self.scope_key or self.workdir

    @property
    def boundary(self) -> int:
        return self.baseline_end if self.active_boundary is None else self.active_boundary


@dataclass(frozen=True)
class ProjectScope:
    """Server-resolved client scope displayed for the user's pairing confirmation."""

    kind: str
    name: str | None = None
    left_directory: str | None = None
    right_directory: str | None = None

    def __post_init__(self) -> None:
        if any(
            value is not None and (not isinstance(value, str) or not value.strip())
            for value in (self.left_directory, self.right_directory)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        if self.kind == "project":
            if (
                not self.name
                or not self.name.strip()
                or self.name != self.name.strip()
                or len(self.name) > 512
            ):
                raise HubError(ErrorCode.INVALID_INPUT)
        elif (
            self.kind != "projectless"
            or self.name is not None
            or self.left_directory is not None
            or self.right_directory is not None
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class BranchOrder:
    displayed_revision: int
    left_snapshot: str
    right_snapshot: str
    choice: str


@dataclass(frozen=True)
class SuccessorIssue:
    endpoint: str
    source_key: str
    snapshot: str
    origin: str
    code: str = "legacy_copy_unresolved"


@dataclass(frozen=True)
class Retirement:
    displayed_revision: int
    guard_revision: int
    retired_at: float


@dataclass(frozen=True)
class Pair:
    pair_id: str
    project: ProjectKey
    title: str
    left: BoundSource
    right: BoundSource
    state: str = "proposed"
    mode: str | None = None
    revision: int = 1
    timeline: tuple[WorkItem, ...] = ()
    decided_revision: int | None = None
    decision: str | None = None
    issue: str | None = None
    project_scope: ProjectScope | None = None
    scope_evidence: str = "unknown"
    format_version: int = 2

    # Populated only when the user confirms the pair with a current runtime observation.
    claude_desktop_id: str | None = None
    left_project: ClientProject | None = None
    right_project: ClientProject | None = None
    last_order: BranchOrder | None = None
    retirement: Retirement | None = None
    predecessors: tuple[str, ...] = ()
    successor_issues: tuple[SuccessorIssue, ...] = ()

    def member(self, side: str) -> BoundSource:
        if side not in ("left", "right"):
            raise HubError(ErrorCode.INVALID_INPUT)
        return self.left if side == "left" else self.right


@dataclass(frozen=True)
class Chunk:
    index: int
    span: ByteRange
    body: ObjectRef
    envelope: ObjectRef
    path: str
    read_code: str


@dataclass(frozen=True)
class Delivery:
    delivery_id: str
    pair_id: str
    side: str
    target: NativeIdentity
    target_snapshot: str
    target_generation: str
    logical_revision: int
    items: tuple[WorkItem, ...]
    body: ObjectRef
    chunks: tuple[Chunk, ...]
    item_spans: tuple[ByteRange, ...]
    exclusions: tuple[Exclusion, ...] = ()
    status: str = "waiting_user"
    revision: int = 1
    capacity: str = "unknown"
    choice: str | None = None
    decided_revision: int | None = None
    received: tuple[ByteRange, ...] = ()
    confirmed_through: int = 0
    issue: str | None = None
    format_version: int = 2
    transform_version: int = 1
    # Renewable observation attached to this batch, not part of its immutable body.
    identity_probe_id: str | None = None
    superseded_by: str | None = None
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        states = {
            "cancelled",
            "prepared",
            "waiting_user",
            "offered",
            "receiving",
            "partial",
            "confirmed",
            "reference_complete",
            "delivery_unknown",
            "blocked",
            "superseded",
        }
        if self.status not in states or self.side not in ("left", "right") or self.revision < 1:
            raise HubError(ErrorCode.INVALID_INPUT)
        if (self.status == "superseded") != (self.superseded_by is not None):
            raise HubError(ErrorCode.INVALID_INPUT)
        if not self.items or len(self.item_spans) != len(self.items) or self.body.size <= 0:
            raise HubError(ErrorCode.INVALID_INPUT)
        end = 0
        for index, chunk in enumerate(self.chunks):
            if (
                chunk.index != index
                or chunk.span.start != end
                or chunk.span.end - chunk.span.start != chunk.body.size
            ):
                raise HubError(ErrorCode.INVALID_INPUT)
            end = chunk.span.end
        if end != self.body.size:
            raise HubError(ErrorCode.INVALID_INPUT)
        end = 0
        for span in self.item_spans:
            if span.start < end or span.end > self.body.size:
                raise HubError(ErrorCode.INVALID_INPUT)
            end = span.end
        if any(span.end > self.body.size for span in self.received):
            raise HubError(ErrorCode.INVALID_INPUT)
        prefix = int(advance_confirmed_prefix(ConfirmedByteOffset(0), self.received))
        if self.confirmed_through != prefix or (
            self.status == "confirmed" and prefix != self.body.size
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class NativeReceipt:
    evidence_id: str
    delivery_id: str
    target: NativeIdentity
    snapshot: str
    call_id: str
    call_origins: tuple[str, ...]
    result_origins: tuple[str, ...]
    chunk_index: int
    span: ByteRange
    body_sha256: str
    call_evidence: tuple[RecordPointer, ...] = ()
    result_evidence: tuple[RecordPointer, ...] = ()
    kind: str = "native_tool_result"


@dataclass(frozen=True)
class SyncDecision:
    subject: str
    kind: str
    revision: int
    choice: str
    decided_at: float
    channel: str = "panel"
    project_scope: ProjectScope | None = None


























