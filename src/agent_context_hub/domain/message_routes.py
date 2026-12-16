"""Session routing values. Installation is consent; native evidence is separate."""

from dataclasses import asdict, dataclass, field
from typing import Literal, cast

from .endpoints import MESSAGE_ENDPOINTS
from .errors import ErrorCode, HubError
from .messaging import identifier, native_uuid

Endpoint = Literal["codex", "claude", "antigravity"]
DeliveryMode = Literal["queue", "insert"]
OriginKind = Literal["human", "automatic", "peer", "notification", "unknown"]
MAX_MESSAGE_BYTES = 16_384
MAX_PAGE_BYTES = 16384
RECEIVER_CLAIM_SECONDS = 2.0
ROUND_CLOSURE_POLICY = "_ach_round_closure_policy"
PERMIT_CLAUDE_CLI = "_ach_permit_claude_cli_version"
POSSIBLE_INTERRUPTION = "native_interruption_possible"
INTERRUPTED_REASONS = frozenset({"native_round_aborted", "native_round_api_error"})


class RouteError(Exception):
    def __init__(
        self,
        code: str,
        candidates: tuple[str, ...] = (),
        *,
        diagnostic: Literal["inventory_timeout", "inventory_incomplete", "inventory_duplicate"]
        | None = None,
        minimum_bytes: int | None = None,
    ) -> None:
        self.minimum_bytes = minimum_bytes
        self.code, self.candidates = code, candidates
        self.inventory_diagnostic = diagnostic
        super().__init__(code)

    def public_details(self) -> dict[str, object]:
        if self.code == "page_too_small" and self.minimum_bytes in (2, 3, 4):
            return {"minimum_bytes": self.minimum_bytes,
                    "hint": f"增大 max_bytes，至少需要 {self.minimum_bytes} 字节。"}
        if self.code == "turn_boundaries_unavailable":
            return {"hint": "省略 last_turns 可按该来源的原生单位读取。"}
        return {"diagnostic": self.inventory_diagnostic} if self.inventory_diagnostic else {}


def session_key(endpoint: str, actor_id: str) -> str:
    profile = MESSAGE_ENDPOINTS.get(endpoint)
    if profile is None or not native_uuid(actor_id, desktop=profile.desktop_id):
        raise HubError(ErrorCode.INVALID_INPUT)
    return endpoint + ":" + actor_id


def split_session(key: str) -> tuple[Endpoint, str]:
    endpoint, separator, actor = key.partition(":")
    if not separator or session_key(endpoint, actor) != key:
        raise HubError(ErrorCode.INVALID_INPUT)
    return cast(Endpoint, endpoint), actor


@dataclass(frozen=True)
class RouteSession:
    session_id: str
    endpoint: Endpoint
    actor_id: str
    native_id: str
    project_key: str
    project_directory: str
    generation: str
    source_path: str
    title: str | None = None
    last_activity: float = 0
    runtime_status: str = "unknown"
    observed_at: float | None = None
    permission_mode: str | None = None
    permission_at: float | None = None
    project_kind: Literal["project", "projectless", "unknown"] = "project"

    def __post_init__(self) -> None:
        if (
            self.session_id != session_key(self.endpoint, self.actor_id)
            or not native_uuid(self.native_id)
            or not all((self.project_key, self.generation, self.source_path))
            or self.project_kind not in ("project", "projectless", "unknown")
            or self.project_kind == "project"
            and not self.project_directory
        ):
            raise HubError(ErrorCode.INVALID_INPUT)

    def public(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "endpoint": self.endpoint,
            "title": self.title,
            "project": {
                "key": self.project_key,
                "directory": self.project_directory if self.project_kind == "project" else None,
                "kind": self.project_kind,
            },
            "runtime_generation": self.generation,
            "runtime_status": self.runtime_status,
            "runtime_evidence": {"observed_at": self.observed_at},
            "last_activity": self.last_activity,
            "permission_observation": {
                "mode": self.permission_mode,
                "observed_at": self.permission_at,
                "source": "native_record" if self.permission_at else "unknown",
                "display_only": True,
            },
        }


@dataclass(frozen=True)
class WakeInput:
    notification_id: str
    permit_id: str
    body_sha256: str
    received_at: float


@dataclass(frozen=True)
class WakeCaller:
    # Verified from the connection's OS owner and the exact CLI ancestor's public registration.
    session: RouteSession
    owner: str
    process_started_at: int
    process_id: int
    idle: bool | None


@dataclass(frozen=True)
class CallerOrigin:
    # Constructed by the verified transport/log adapter, never model parameters.
    session: RouteSession
    turn_id: str
    root_id: str
    kind: OriginKind
    parent_ids: tuple[str, ...] = ()
    input_hashes: tuple[str, ...] = ()
    wake_inputs: tuple[WakeInput, ...] = ()
    runtime_identity: dict[str, object] = field(default_factory=dict)
    peer_item_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteInput:
    target_session_id: str
    request_key: str
    task_body: str
    delivery_mode: DeliveryMode = "insert"
    context_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        split_session(self.target_session_id)
        if (
            not identifier(self.request_key, 128)
            or not identifier(self.task_body, MAX_MESSAGE_BYTES)
            or len(self.task_body.encode("utf-8")) > MAX_MESSAGE_BYTES
            or self.delivery_mode not in ("queue", "insert")
            or len(self.context_refs) > 16
            or any(not identifier(value, 512) for value in self.context_refs)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class RouteEnvelope:
    message_id: str
    body: str
    body_sha256: str
    kind: Literal["task", "reply_ready"] = "task"


@dataclass(frozen=True)
class RouteTask:
    request_id: str
    request_key: str
    fingerprint: str
    sender: RouteSession
    receiver: RouteSession
    source_turn: str
    chain_id: str | None
    parent_request_ids: tuple[str, ...]
    mode: DeliveryMode
    envelope: RouteEnvelope
    created_at: float
    sequence: int = 0
    revision: int = 1
    state: str = "queued"
    reason: str | None = None
    budget_reserved: bool = False
    permit_id: str | None = None
    permit_at: float | None = None
    anchor: dict[str, object] = field(default_factory=dict)
    native_round: str | None = None
    native_input: str | None = None
    actual_mode: str | None = None
    reply_group_id: str | None = None
    origin_candidates: tuple[str, ...] = ()
    execution_owner: str | None = None
    source_evidence: tuple[dict[str, object], ...] = ()
    budget_epoch: int = 0
    member_anchors: tuple[dict[str, object], ...] = ()
    receiver_result: tuple[str, str | None] | None = None

    @property
    def tracks_interruption(self) -> bool:
        policy = self.anchor.get(ROUND_CLOSURE_POLICY)
        return type(policy) is int and policy == 1

    def has_window(self, evidence: tuple[dict[str, object], ...]) -> bool:
        for item in evidence:
            ref = item.get("window_object")
            start, end = item.get("start"), item.get("end")
            if (
                item.get("session_id") == self.receiver.session_id
                and item.get("native_generation") == self.receiver.generation
                and type(start) is int and type(end) is int and 0 <= start < end
                and isinstance(ref, dict) and type(ref.get("size")) is int
                and ref.get("size") == end - start
                and isinstance(ref.get("sha256"), str) and len(ref["sha256"]) == 64
                and all(c in "0123456789abcdef" for c in ref["sha256"])
            ):
                return True
        return False

    def may_close_round(self, root: str | None, item: str | None, mode: str | None) -> bool:
        return (
            self.tracks_interruption and self.state == "awaiting_reply"
            and self.permit_id is not None and self.reply_group_id is None
            and bool(root and item) and mode in ("queue", "insert")
            and (root, item, mode) == (self.native_round, self.native_input, self.actual_mode)
            and self.has_window(self.source_evidence)
        )

    def has_activity(self, root: str, item: str) -> bool:
        return any(
            e.get("kind") == "assistant_activity"
            and e.get("native_round") == root
            and e.get("native_input") == item
            for e in self.source_evidence
        )

    def public(self) -> dict[str, object]:
        hint = self.state == "awaiting_reply" and self.reason == POSSIBLE_INTERRUPTION
        reason = self.reason
        if hint:
            reason = "native_end_pending" if self.native_input else "native_input_pending"
        delivery = "not_issued" if not self.permit_id else "unconfirmed"
        if self.native_input or self.reply_group_id:
            delivery = "confirmed"
        elif self.state == "not_sent":
            delivery = "not_sent"
        execution = "unconfirmed"
        if self.reply_group_id:
            execution = "replied"
        elif self.state == "abandoned" and self.reason in INTERRUPTED_REASONS:
            execution = "interrupted"
        elif self.native_input and self.native_round and self.has_activity(
            self.native_round, self.native_input
        ):
            execution = "observed"
        return {
            "receipt_version": 2,
            "delivery_status": delivery,
            "execution_status": execution,
            "request_id": self.request_id,
            "request_key": self.request_key,
            "revision": self.revision,
            "sender": self.sender.public(),
            "receiver": self.receiver.public(),
            "origin_chain_id": self.chain_id,
            "parent_request_ids": list(self.parent_request_ids),
            "delivery_mode": self.mode,
            "effective_mode": self.actual_mode,
            "enqueue_sequence": self.sequence,
            "state": self.state,
            "reason": reason,
            **({"interruption_hint": "possible"} if hint else {}),
            "origin_candidates": list(self.origin_candidates),
            "native_turn_id": self.native_round,
            "native_root_id": self.native_input,
            "submitted_at": self.permit_at,
            "reply_group_id": self.reply_group_id,
            "reply_available": self.reply_group_id is not None,
            "created_at": self.created_at,
            "coverage": "not_asserted",
            "independent_completion": False,
            "source_evidence": list(self.source_evidence),
            "receiver_result": self.receiver_result,
        }


@dataclass(frozen=True)
class ChainOrigin:
    chain_id: str
    root_session: str
    root_turn: str
    parents: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplyGroup:
    reply_group_id: str
    receiver_session_id: str
    receiver_generation: str
    native_round: str
    final_item_id: str
    text: str
    sha256: str
    members: tuple[str, ...]
    source_evidence: tuple[dict[str, object], ...]
    created_at: float
    native_input_count: int = 1

    @property
    def shared(self) -> bool:
        return len(self.members) > 1 or self.native_input_count > 1


@dataclass(frozen=True)
class RouteObservation:
    request_id: str
    state: str
    reason: str | None = None
    native_round: str | None = None
    native_input: str | None = None
    actual_mode: str | None = None
    final: ReplyGroup | None = None
    evidence: tuple[dict[str, object], ...] = ()
    assistant_activity: bool = False

    @property
    def closes_interrupted_round(self) -> bool:
        return (
            self.state == "abandoned" and self.reason in INTERRUPTED_REASONS and self.final is None
        )


@dataclass(frozen=True)
class RouteAttempt:
    state: Literal["not_sent", "write_unconfirmed", "unknown"]
    reason: str | None = None


@dataclass(frozen=True)
class NativeRoute:
    route_id: str
    qualification: str = "candidate"
    reason: str | None = "native_route_unverified"
    queue: bool = False
    insert: bool = False
    wake: bool = False
    may_switch_window: bool = True

    def public(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class ReplyNotice:
    notification_id: str
    reply_group_id: str
    recipient: RouteSession
    request_ids: tuple[str, ...]
    chain_ids: tuple[str, ...]
    envelope: RouteEnvelope
    state: str = "pending"
    permit_id: str | None = None
    reason: str | None = None
    revision: int = 1
    anchor: dict[str, object] = field(default_factory=dict)
    permit_at: float | None = None
    execution_owner: str | None = None
    receiver_result: tuple[str, str | None] | None = None
    delivery_channel: str = "peer"
    wake_text: str | None = None
    wake_body_sha256: str | None = None
    wake_waiter_id: str | None = None
    exit_reported_at: float | None = None


@dataclass(frozen=True)
class ReceiverLeaseV2:
    session: RouteSession
    boot_id: str
    lease_hash: str
    instance_id: str
    expires_at: float
    runtime_status: str
    status_at: float | None
    process_generation: str
    versions: tuple[str, str, str]
