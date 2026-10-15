"""Mode B value contracts. No transport, storage, discovery or client access."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import ClassVar

from .errors import ErrorCode, HubError
from .models import ByteRange

MAX_WAIT_SECONDS = 40
MAX_FRAME_BYTES = 4096
MAX_REPLY_PAGE_BYTES = 16384
MAX_DISPATCHES_PER_TURN = 3


def native_uuid(value: str, *, desktop: bool = False) -> bool:
    if not isinstance(value, str):
        return False
    if desktop:
        if not value.startswith("local_"):
            return False
        value = value[6:]
    return (
        len(value) == 36
        and all(value[i] == "-" for i in (8, 13, 18, 23))
        and all(c in "0123456789abcdef" for i, c in enumerate(value) if i not in (8, 13, 18, 23))
    )


def identifier(value: str, limit: int = 512) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= limit or "\x00" in value:
        return False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeError:
        return False
    return True


def digest(value: str) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


@dataclass(frozen=True)
class CodexCaller:
    """Produced by the host-context adapter, never by ordinary tool arguments."""

    thread_id: str
    turn_id: str
    source: ClassVar[str] = "x-codex-turn-metadata"

    def __post_init__(self) -> None:
        if not native_uuid(self.thread_id) or not native_uuid(self.turn_id):
            raise HubError(ErrorCode.CALLER_IDENTITY_UNVERIFIED)


@dataclass(frozen=True)
class ProcessGeneration:
    """Native birth marker plus receiver instance ID; not lease wall-clock time."""

    pid: int
    started_at: int
    instance_id: str

    def __post_init__(self) -> None:
        if (
            type(self.pid) is not int
            or self.pid <= 0
            or type(self.started_at) is not int
            or self.started_at <= 0
            or not native_uuid(self.instance_id)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ReceiverIdentity:
    desktop_id: str
    native_session_id: str
    project_id: str
    generation: ProcessGeneration

    def __post_init__(self) -> None:
        if (
            not native_uuid(self.desktop_id, desktop=True)
            or not native_uuid(self.native_session_id)
            or not identifier(self.project_id)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class MessageBinding:
    """Persisted panel decision; constructing this value does not authorize an API."""

    binding_id: str
    revision: int
    codex_thread_id: str
    codex_project_id: str
    claude_desktop_id: str
    claude_native_id: str
    claude_project_id: str
    panel_decision_id: str
    enabled: bool = True

    def __post_init__(self) -> None:
        if (
            not all(
                native_uuid(v)
                for v in (
                    self.binding_id,
                    self.codex_thread_id,
                    self.claude_native_id,
                    self.panel_decision_id,
                )
            )
            or not native_uuid(self.claude_desktop_id, desktop=True)
            or not all(identifier(v) for v in (self.codex_project_id, self.claude_project_id))
            or type(self.revision) is not int
            or self.revision < 1
            or type(self.enabled) is not bool
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


def authorize_binding(
    binding: MessageBinding,
    caller: CodexCaller,
    codex_project_id: str,
    receiver: ReceiverIdentity,
) -> None:
    """Project/receiver arguments must come from verified ports, not the model."""
    if not binding.enabled or binding.codex_thread_id != caller.thread_id:
        raise HubError(ErrorCode.CALLER_NOT_BOUND)
    if (binding.codex_project_id, binding.claude_project_id) != (
        codex_project_id,
        receiver.project_id,
    ):
        raise HubError(ErrorCode.PROJECT_MISMATCH)
    if (binding.claude_desktop_id, binding.claude_native_id) != (
        receiver.desktop_id,
        receiver.native_session_id,
    ):
        raise HubError(ErrorCode.TARGET_CHANGED)


@dataclass(frozen=True)
class RoundKey:
    codex_thread_id: str
    claude_desktop_id: str
    user_turn_id: str

    def __post_init__(self) -> None:
        if (
            not native_uuid(self.codex_thread_id)
            or not native_uuid(self.user_turn_id)
            or not native_uuid(self.claude_desktop_id, desktop=True)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)

    @classmethod
    def for_caller(cls, caller: CodexCaller, binding: MessageBinding) -> RoundKey:
        if caller.thread_id != binding.codex_thread_id:
            raise HubError(ErrorCode.CALLER_NOT_BOUND)
        return cls(caller.thread_id, binding.claude_desktop_id, caller.turn_id)


def check_round_budget(claimed: int) -> None:
    if type(claimed) is not int or claimed < 0:
        raise HubError(ErrorCode.INVALID_INPUT)
    if claimed >= MAX_DISPATCHES_PER_TURN:
        raise HubError(ErrorCode.ROUND_LIMIT_REACHED)


def wait_budget(seconds: int) -> int:
    if type(seconds) is not int or not 0 <= seconds <= MAX_WAIT_SECONDS:
        raise HubError(ErrorCode.INVALID_INPUT)
    return seconds


def check_frame_size(serialized_bytes: int) -> None:
    """The receiver must apply this to the complete native frame before I/O."""
    if type(serialized_bytes) is not int or serialized_bytes < 1:
        raise HubError(ErrorCode.INVALID_INPUT)
    if serialized_bytes > MAX_FRAME_BYTES:
        raise HubError(ErrorCode.MESSAGE_TOO_LARGE)


class MessageState(StrEnum):
    CREATED = "created"
    BUSY_NOT_SENT = "busy_not_sent"
    CLAIMED = "claimed"
    WRITE_UNCONFIRMED = "write_unconfirmed"
    UNKNOWN_AFTER_CLAIM = "unknown_after_claim"
    DELIVERED = "delivered"
    REPLY_PENDING = "reply_pending"
    COMPLETION_UNCONFIRMED = "completion_unconfirmed"
    AWAITING_PERMISSION = "awaiting_permission"
    AWAITING_USER = "awaiting_user"
    INTERRUPTED_UNKNOWN = "interrupted_unknown"
    COMPACTED_UNKNOWN = "compacted_unknown"
    SIDECHAIN_UNKNOWN = "sidechain_unknown"
    LENGTH_LIMITED_UNKNOWN = "length_limited_unknown"
    SCHEMA_MISMATCH = "schema_mismatch"
    REPLY_RECEIVED = "reply_received"
    ABANDONED_BY_USER = "abandoned_by_user"
    NOT_SENT_CONFIRMED = "not_sent_confirmed"

    @property
    def holds_receiver_slot(self) -> bool:
        return self not in (
            self.BUSY_NOT_SENT,
            self.NOT_SENT_CONFIRMED,
            self.REPLY_RECEIVED,
            self.ABANDONED_BY_USER,
        )


@dataclass(frozen=True)
class SourceEvidence:
    source_id: str
    generation: str
    span: ByteRange
    sha256: str

    def __post_init__(self) -> None:
        if (
            not identifier(self.source_id)
            or not identifier(self.generation)
            or not digest(self.sha256)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class MessageRecord:
    evidence: SourceEvidence
    raw: bytes


@dataclass(frozen=True)
class ReplyAnchor:
    source_id: str
    generation: str
    after_byte: int

    def __post_init__(self) -> None:
        if (
            not identifier(self.source_id)
            or not identifier(self.generation)
            or type(self.after_byte) is not int
            or self.after_byte < 0
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ObserveRequest:
    request_id: str
    message_id: str
    receiver: ReceiverIdentity
    anchor: ReplyAnchor
    expected_body: str

    def __post_init__(self) -> None:
        if (
            not native_uuid(self.request_id)
            or not native_uuid(self.message_id)
            or not identifier(self.expected_body, MAX_FRAME_BYTES)
            or len(self.expected_body.encode("utf-8")) > MAX_FRAME_BYTES
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


class CompletionMethod(StrEnum):
    STOP_SUMMARY = "stop_hook_summary"
    REGISTRY_IDLE = "registry_idle"


@dataclass(frozen=True)
class CompletionProof:
    """A native-verification port result, not a log field or model declaration."""

    request_id: str
    root_uuid: str
    final_record_uuid: str
    receiver: ReceiverIdentity
    anchor: ReplyAnchor
    observed_through: int
    method: CompletionMethod
    evidence: SourceEvidence
    observed_at: float
    state_updated_at: float | None = None

    def __post_init__(self) -> None:
        if (
            not all(
                native_uuid(v) for v in (self.request_id, self.root_uuid, self.final_record_uuid)
            )
            or type(self.observed_through) is not int
            or self.observed_through < self.anchor.after_byte
            or not isinstance(self.method, CompletionMethod)
            or type(self.observed_at) not in (int, float)
            or not 0 <= self.observed_at < 1e12
            or self.state_updated_at is not None
            and (
                type(self.state_updated_at) not in (int, float)
                or not 0 <= self.state_updated_at <= self.observed_at
            )
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ObserverCapabilities:
    """Trusted composition policy. Unqualified native shapes remain pending."""

    completion_methods: tuple[CompletionMethod, ...] = ()
    tool_results: bool = False

    def __post_init__(self) -> None:
        if type(self.tool_results) is not bool or any(
            not isinstance(v, CompletionMethod) for v in self.completion_methods
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class PeerLabels:
    self_sent: bool
    sender_label: str

    def __post_init__(self) -> None:
        if (
            type(self.self_sent) is not bool
            or not isinstance(self.sender_label, str)
            or len(self.sender_label) > 512
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ObservedReply:
    request_id: str
    message_id: str
    text: str
    evidence: tuple[SourceEvidence, ...]
    completion: CompletionProof


@dataclass(frozen=True)
class ReplyObservation:
    request_id: str
    state: MessageState
    reason: str
    root_evidence: SourceEvidence | None = None
    peer: PeerLabels | None = None
    reply: ObservedReply | None = None
    capability_verified: bool = False


@dataclass(frozen=True)
class ReplyCursor:
    request_id: str
    reply_message_id: str
    reply_sha256: str
    next_byte: int

    def __post_init__(self) -> None:
        if (
            not native_uuid(self.request_id)
            or not identifier(self.reply_message_id)
            or not digest(self.reply_sha256)
            or type(self.next_byte) is not int
            or self.next_byte < 0
        ):
            raise HubError(ErrorCode.REPLY_CURSOR_INVALID)


@dataclass(frozen=True)
class ReplyPage:
    request_id: str
    reply_message_id: str
    reply_sha256: str
    returned_byte_range: tuple[int, int]
    total_bytes: int
    text: str
    truncated: bool
    next_cursor: ReplyCursor | None
    source_evidence: tuple[SourceEvidence, ...]
    agent_output_not_user_instruction: bool = field(default=True, init=False)

    @property
    def start(self) -> int:
        return self.returned_byte_range[0]

    @property
    def end(self) -> int:
        return self.returned_byte_range[1]


@dataclass(frozen=True)
class MessageReceipt:
    request_id: str
    request_key: str
    binding_id: str
    binding_revision: int
    caller: CodexCaller
    receiver: ReceiverIdentity
    native_message_id: str
    body_sha256: str | None
    state: MessageState

    @property
    def round_key(self) -> RoundKey:
        return RoundKey(self.caller.thread_id, self.receiver.desktop_id, self.caller.turn_id)

    @property
    def receiver_slot_key(self) -> str:
        # Bindings and process generations cannot open a second pending slot.
        return self.receiver.desktop_id

    def __post_init__(self) -> None:
        if (
            not all(
                native_uuid(v) for v in (self.request_id, self.binding_id, self.native_message_id)
            )
            or not identifier(self.request_key, 128)
            or type(self.binding_revision) is not int
            or self.binding_revision < 1
            or self.body_sha256 is not None
            and not digest(self.body_sha256)
            or self.body_sha256 is None
            and self.state
            not in (
                MessageState.CREATED,
                MessageState.BUSY_NOT_SENT,
                MessageState.NOT_SENT_CONFIRMED,
                MessageState.ABANDONED_BY_USER,
            )
            or not isinstance(self.state, MessageState)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ReceiverLease:
    """Hub-side lease metadata; expires_at is Unix seconds.

    Native messaging credentials and pipe addresses never belong here.
    """

    lease_id: str
    receiver: ReceiverIdentity
    service_instance_id: str
    binding_id: str
    binding_revision: int
    token_sha256: str
    expires_at: float

    def __post_init__(self) -> None:
        if (
            not all(
                native_uuid(v) for v in (self.lease_id, self.service_instance_id, self.binding_id)
            )
            or type(self.binding_revision) is not int
            or self.binding_revision < 1
            or not digest(self.token_sha256)
            or type(self.expires_at) not in (int, float)
            or not 0 < self.expires_at < 1e12
        ):
            raise HubError(ErrorCode.INVALID_INPUT)

    def usable_for(
        self,
        current: ReceiverIdentity,
        now: float,
        *,
        service_instance_id: str,
        binding: MessageBinding,
    ) -> bool:
        # Re-registration must replace the generation/lease, even after a normal restart.
        return (
            self.receiver == current
            and self.service_instance_id == service_instance_id
            and self.binding_id == binding.binding_id
            and self.binding_revision == binding.revision
            and binding.enabled
            and (binding.claude_desktop_id, binding.claude_native_id, binding.claude_project_id)
            == (current.desktop_id, current.native_session_id, current.project_id)
            and type(now) in (int, float)
            and 0 <= now < self.expires_at
        )
