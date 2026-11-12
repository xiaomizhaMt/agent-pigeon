"""Historical dispatch values. Native credentials and pipe endpoints are never fields."""

from dataclasses import dataclass

from .errors import ErrorCode, HubError
from .messaging import (
    MAX_FRAME_BYTES,
    CodexCaller,
    MessageBinding,
    MessageReceipt,
    ReceiverLease,
    ReplyAnchor,
    ReplyObservation,
    digest,
    identifier,
    native_uuid,
)
from .messaging_peers import PeerDescriptor, ReceiverSnapshot
from .models import ObjectRef

UNCLAIMED_SECONDS = 15
WRITE_PERMIT_SECONDS = 3
WORKER_SECONDS = 5


@dataclass(frozen=True)
class DispatchContext:
    binding: MessageBinding
    sender: PeerDescriptor
    receiver: ReceiverSnapshot
    lease: ReceiverLease


@dataclass(frozen=True)
class TaskReference:
    kind: str
    reference_id: str
    start: int
    length: int

    def __post_init__(self) -> None:
        if (
            self.kind not in ("archive", "receipt")
            or not identifier(self.reference_id)
            or type(self.start) is not int
            or self.start < 0
            or type(self.length) is not int
            or self.length < 1
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class DispatchInput:
    binding_id: str
    request_key: str
    task_body: str
    context_refs: tuple[TaskReference, ...] = ()

    def __post_init__(self) -> None:
        if (
            not native_uuid(self.binding_id)
            or not identifier(self.request_key, 128)
            or not identifier(self.task_body, MAX_FRAME_BYTES)
            or self.task_body.endswith(("\r", "\n"))
            or len(self.context_refs) > 16
        ):
            raise HubError(ErrorCode.INVALID_INPUT)
        if len(self.task_body.encode("utf-8")) > MAX_FRAME_BYTES:
            raise HubError(ErrorCode.MESSAGE_TOO_LARGE)


@dataclass(frozen=True)
class FrozenMessage:
    body: str
    body_sha256: str
    frame: str

    def __post_init__(self) -> None:
        if (
            not identifier(self.body, MAX_FRAME_BYTES)
            or not digest(self.body_sha256)
            or not identifier(self.frame, MAX_FRAME_BYTES + 1)
            or len(self.frame.encode("utf-8")) > MAX_FRAME_BYTES
        ):
            raise HubError(ErrorCode.MESSAGE_TOO_LARGE)


@dataclass(frozen=True)
class MessageSource:
    """Private, verified log selection. Only the anchor is exposed in receipts."""

    locator: str
    anchor: ReplyAnchor
    guard_start: int
    guard_sha256: str
    latest_activity_at: float | None

    def __post_init__(self) -> None:
        if (
            not identifier(self.locator, 32767)
            or type(self.guard_start) is not int
            or not 0 <= self.guard_start <= self.anchor.after_byte
            or not digest(self.guard_sha256)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ReceiverReadiness:
    snapshot: ReceiverSnapshot
    idle: bool | None
    checked_at: float
    status_updated_at: float | None

    def permits(self, source: MessageSource, now: float) -> bool:
        return (
            self.idle is True
            and 0 <= now - self.checked_at <= 3
            and self.status_updated_at is not None
            and source.latest_activity_at is not None
            and source.latest_activity_at <= self.status_updated_at <= self.checked_at
        )


@dataclass(frozen=True)
class MessageTask:
    receipt: MessageReceipt
    input: DispatchInput
    input_sha256: str
    binding: MessageBinding
    sender: PeerDescriptor
    receiver: ReceiverSnapshot
    created_at: float
    revision: int = 1
    claim_id: str | None = None
    claim_instance: str | None = None
    claimed_at: float | None = None
    round_number: int | None = None
    frozen: FrozenMessage | None = None
    source: MessageSource | None = None
    permit_id: str | None = None
    permit_expires_at: float | None = None
    observation: ReplyObservation | None = None
    evidence_object: ObjectRef | None = None
    reason: str = "created_not_sent"

    def __post_init__(self) -> None:
        if (
            not digest(self.input_sha256)
            or self.receipt.binding_id != self.binding.binding_id
            or self.receipt.request_key != self.input.request_key
            or self.receipt.receiver != self.receiver.identity
            or self.receipt.caller.thread_id != self.sender.actor_id
            or type(self.revision) is not int
            or self.revision < 1
            or not identifier(self.reason, 128)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class WriteTicket:
    request_id: str
    claim_id: str
    permit_id: str
    service_instance_id: str
    receiver: ReceiverSnapshot
    source: MessageSource
    frozen: FrozenMessage
    expires_at: float


@dataclass(frozen=True)
class WorkerResult:
    # not_sent is admitted only from an executor that never called WriteFile on the message frame.
    state: str
    reason: str

    def __post_init__(self) -> None:
        allowed = {
            "not_sent": (
                "preflight_rejected",
                "pipe_open_failed",
                "auth_failed",
                "expired_permit",
                "worker_start_failed",
                "binding_changed",
                "busy_before_write",
            ),
            "write_unconfirmed": ("frame_written",),
            "unknown_after_claim": (
                "frame_write_failed",
                "worker_timeout",
                "worker_cancelled",
                "worker_failed",
            ),
        }
        if self.reason not in allowed.get(self.state, ()):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class TaskView:
    receipt: MessageReceipt
    revision: int
    reason: str
    round_number: int | None
    claimed_at: float | None
    observation: ReplyObservation | None


def owned(task: MessageTask, caller: CodexCaller) -> None:
    # History stays readable by its native owner after a turn, binding or lease changes.
    if task.receipt.caller.thread_id != caller.thread_id:
        raise HubError(ErrorCode.CALLER_NOT_BOUND)


def task_view(task: MessageTask) -> TaskView:
    # Replies are read separately in bounded pages, not in every status/wait response.
    from dataclasses import replace

    observation = replace(task.observation, reply=None) if task.observation else None
    return TaskView(
        task.receipt, task.revision, task.reason, task.round_number, task.claimed_at, observation
    )
