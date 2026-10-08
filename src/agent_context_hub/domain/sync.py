"""Sync state and rules. Native formats, persistence and transport stay outside this module."""

from dataclasses import dataclass, replace

from .archive import ArchiveGap, RecordPointer
from .errors import ErrorCode, HubError
from .intervals import advance_confirmed_prefix, merge_coverage
from .inventory import inventory_scope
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
class SourceView:
    source_key: str
    snapshot: str
    generation: str
    identity: NativeIdentity
    project: ProjectKey
    title: str | None
    branch: str
    anchors: tuple[Anchor, ...]
    items: tuple[WorkItem, ...]
    excluded: tuple[tuple[int, str, str], ...]
    blockers: tuple[str, ...]
    complete_end: int
    blocking_issues: tuple[ArchiveGap, ...] = ()
    client_project: ClientProject = ClientProject()
    warnings: tuple[str, ...] = ()
    legacy_copy_issues: tuple[str, ...] = ()


def blockers_after(view: SourceView, boundary: int) -> tuple[str, ...]:
    if not view.blocking_issues:
        return view.blockers
    return tuple(
        sorted(
            {
                issue.code
                for issue in view.blocking_issues
                if issue.start is None or issue.start >= boundary
            }
        )
    )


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


@dataclass(frozen=True)
class CapacityObservation:
    target: NativeIdentity
    snapshot: str
    observed_at: float
    total: int | None
    used: int | None
    increment_upper_bound: int | None
    reserve: int
    method: str


def assess_capacity(
    value: CapacityObservation | None, target: NativeIdentity, snapshot: str, now: float
) -> str:
    if value is None or value.target != target or value.snapshot != snapshot:
        return "unknown"
    if not 0 <= now - value.observed_at <= 30 or not value.method:
        return "unknown"
    values = (value.total, value.used, value.increment_upper_bound, value.reserve)
    if any(type(x) is not int or x < 0 for x in values if x is not None) or None in values:
        return "unknown"
    assert value.total is not None and value.used is not None
    assert value.increment_upper_bound is not None
    if value.total <= 0 or value.used > value.total:
        return "unknown"
    return (
        "fits"
        if value.used + value.increment_upper_bound + value.reserve <= value.total
        else "insufficient"
    )


def check_titles(left: SourceView, right: SourceView) -> None:
    if (
        {left.identity.endpoint, right.identity.endpoint} != {"codex", "claude"}
        or not left.title
        or not right.title
        or not left.title.strip()
        or left.title.strip() != right.title.strip()
        or left.identity == right.identity
    ):
        raise HubError(ErrorCode.INVALID_INPUT)


def bind(view: SourceView) -> BoundSource:
    origins = tuple(item.origin for item in view.items)
    return BoundSource(
        view.source_key,
        view.identity,
        view.generation,
        view.snapshot,
        view.branch,
        view.anchors,
        origins,
        origins,
        view.complete_end,
        view.project,
        view.client_project.workspace_key if view.identity.endpoint == "claude" else None,
        stable_scope(view.client_project),
    )


def stable_scope(project: ClientProject) -> ProjectKey | None:
    return inventory_scope(project)


def confirm_pair(
    pair: Pair,
    choice: str,
    revision: int,
    left: SourceView,
    right: SourceView,
    project_scope: ProjectScope | None = None,
) -> Pair:
    if pair.state != "proposed":
        if (
            pair.decided_revision == revision
            and pair.decision == choice
            and pair.project_scope == project_scope
        ):
            return pair
        raise HubError(ErrorCode.STALE_DECISION)
    if pair.revision != revision or choice not in (
        "full_to_left",
        "full_to_right",
        "from_boundaries",
        "reject",
    ):
        raise HubError(ErrorCode.STALE_DECISION)
    # The panel approves these exact snapshots, not whatever a later scan happens to find.
    if (left.snapshot, right.snapshot) != (pair.left.snapshot, pair.right.snapshot):
        raise HubError(ErrorCode.STALE_DECISION)
    check_titles(left, right)
    if choice != "reject" and project_scope is None:
        raise HubError(ErrorCode.PAIRING_REQUIRED)
    if choice != "reject":
        left_start = 0 if choice == "full_to_right" else left.complete_end
        right_start = 0 if choice == "full_to_left" else right.complete_end
        if blockers_after(left, left_start) or blockers_after(right, right_start):
            raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    timeline = (
        right.items if choice == "full_to_left" else left.items if choice == "full_to_right" else ()
    )
    return replace(
        pair,
        left=bind(left),
        right=bind(right),
        timeline=timeline,
        state="rejected" if choice == "reject" else "active",
        mode=choice,
        decision=choice,
        decided_revision=revision,
        revision=revision + 1,
        project_scope=project_scope,
        scope_evidence="panel_confirmation" if project_scope else "unknown",
    )


def check_extension(bound: BoundSource, view: SourceView) -> None:
    if (bound.source_key, bound.identity, bound.generation) != (
        view.source_key,
        view.identity,
        view.generation,
    ):
        raise HubError(ErrorCode.TARGET_CHANGED)
    if bound.identity.endpoint == "claude" and bound.workspace_key is not None:
        if view.client_project.kind == "unknown":
            raise HubError(ErrorCode.PROJECT_UNKNOWN)
        if bound.workspace_key != view.client_project.workspace_key:
            raise HubError(ErrorCode.TARGET_CHANGED)
    elif bound.workdir != view.project:
        raise HubError(ErrorCode.TARGET_CHANGED)
    anchors = {item.ordinal: item.sha256 for item in view.anchors}
    if any(anchors.get(a.ordinal) != a.sha256 for a in bound.anchors):
        raise HubError(ErrorCode.TARGET_CHANGED)


def extend_pair(
    pair: Pair,
    left: SourceView,
    right: SourceView,
    copies: frozenset[str],
    *,
    order: str | None = None,
) -> Pair:
    if pair.state != "active":
        raise HubError(ErrorCode.PAIRING_REQUIRED)
    check_extension(pair.left, left)
    check_extension(pair.right, right)
    if left.title is None or right.title is None or left.title.strip() != right.title.strip():
        raise HubError(ErrorCode.TARGET_CHANGED)
    if blockers_after(left, pair.left.boundary) or blockers_after(right, pair.right.boundary):
        raise HubError(ErrorCode.UNSUPPORTED_FORMAT)
    additions = []
    members = []
    for old, view in ((pair.left, left), (pair.right, right)):
        fresh = tuple(
            i
            for i in view.items
            if i.origin not in old.seen
            and i.origin not in copies
            and i.source_span.end > old.boundary
        )
        additions.append(fresh)
        known = tuple(dict.fromkeys((*old.known, *(i.origin for i in fresh))))
        members.append(
            replace(
                old,
                snapshot=view.snapshot,
                branch=view.branch,
                anchors=view.anchors,
                seen=tuple(i.origin for i in view.items),
                known=known,
            )
        )
    if order is not None and (
        order not in ("left_first", "right_first") or not additions[0] or not additions[1]
    ):
        raise HubError(ErrorCode.STALE_DECISION)
    if additions[0] and additions[1] and order is None:
        raise HubError(ErrorCode.DIVERGED)
    ordered = additions if order != "right_first" else list(reversed(additions))
    return replace(
        pair,
        left=members[0],
        right=members[1],
        title=left.title.strip(),
        timeline=(*pair.timeline, *ordered[0], *ordered[1]),
        revision=pair.revision + 1,
    )


def missing_items(pair: Pair, side: str) -> tuple[WorkItem, ...]:
    member = pair.member(side)
    known = frozenset((*member.known, *member.carried_known))
    return tuple(item for item in pair.timeline if item.origin not in known)


def apply_receipts(delivery: Delivery, receipts: tuple[NativeReceipt, ...]) -> Delivery:
    spans = list(delivery.received)
    for receipt in receipts:
        if (receipt.delivery_id, receipt.target) != (delivery.delivery_id, delivery.target):
            raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
        if not 0 <= receipt.chunk_index < len(delivery.chunks):
            raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
        chunk = delivery.chunks[receipt.chunk_index]
        if receipt.span != chunk.span or receipt.body_sha256 != chunk.body.sha256:
            raise HubError(ErrorCode.INSUFFICIENT_EVIDENCE)
        spans.append(receipt.span)
    received = merge_coverage(tuple(spans))
    prefix = int(advance_confirmed_prefix(ConfirmedByteOffset(0), received))
    status = (
        "confirmed"
        if prefix == delivery.body.size
        else "partial"
        if received
        else "delivery_unknown"
    )
    return replace(
        delivery,
        received=received,
        confirmed_through=prefix,
        status=status,
        revision=delivery.revision + 1,
    )


def credit_pair(pair: Pair, delivery: Delivery) -> Pair:
    member = pair.member(delivery.side)
    if member.identity != delivery.target or member.generation != delivery.target_generation:
        raise HubError(ErrorCode.TARGET_CHANGED)
    credited = tuple(
        item.origin
        for item, span in zip(delivery.items, delivery.item_spans, strict=True)
        if any(r.start <= span.start and r.end >= span.end for r in delivery.received)
    )
    known = tuple(dict.fromkeys((*member.known, *credited)))
    if known == member.known:
        return pair
    updated = replace(member, known=known)
    if delivery.side == "left":
        return replace(pair, left=updated, revision=pair.revision + 1)
    return replace(pair, right=updated, revision=pair.revision + 1)


def logical_prefix(pair: Pair, side: str) -> int:
    known = frozenset(pair.member(side).known)
    for index, item in enumerate(pair.timeline):
        if item.origin not in known:
            return index
    return len(pair.timeline)


def continuation_prefix(pair: Pair, side: str) -> int:
    member = pair.member(side)
    known = frozenset((*member.known, *member.carried_known))
    return next(
        (i for i, item in enumerate(pair.timeline) if item.origin not in known), len(pair.timeline)
    )
