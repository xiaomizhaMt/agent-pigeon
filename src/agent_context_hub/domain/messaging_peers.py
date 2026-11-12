"""Historical enrollment and shared receiver presence; no native credentials or pipe addresses."""

from dataclasses import dataclass

from .errors import ErrorCode, HubError
from .messaging import ProcessGeneration, ReceiverIdentity, identifier, native_uuid
from .projects import ClientProject

PEER_TTL = 20
JOIN_TTL = 600
PREVIEW_TTL = 120


@dataclass(frozen=True)
class PeerDescriptor:
    endpoint: str
    actor_id: str
    native_id: str
    title: str | None
    project: ClientProject

    def __post_init__(self) -> None:
        if (
            self.endpoint not in ("codex", "claude")
            or not native_uuid(self.native_id)
            or not native_uuid(self.actor_id, desktop=self.endpoint == "claude")
            or self.endpoint == "codex"
            and self.actor_id != self.native_id
            or self.endpoint == "claude"
            and self.project.desktop_id != self.actor_id
            or self.title is not None
            and not identifier(self.title)
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
        if self.project.kind == "unknown":
            raise HubError(ErrorCode.PROJECT_UNKNOWN)

    @property
    def key(self) -> str:
        return self.endpoint + ":" + self.actor_id

    @property
    def project_id(self) -> str:
        return self.project.project_id or "client-projectless:" + (self.project.workspace_key or "")

    def same_identity(self, other: PeerDescriptor) -> bool:
        return (
            self.key == other.key
            and self.native_id == other.native_id
            and self.project_id == other.project_id
            and self.project.directory == other.project.directory
        )


@dataclass(frozen=True)
class PermissionObservation:
    mode: str | None = None
    observed_at: float | None = None
    source: str = "unknown"

    def __post_init__(self) -> None:
        if self.mode is None:
            if self.observed_at is not None or self.source != "unknown":
                raise HubError(ErrorCode.INVALID_INPUT)
        elif (
            not identifier(self.mode, 80)
            or self.source != "native_prompt_record"
            or type(self.observed_at) not in (int, float)
            or self.observed_at is None
            or not 0 < self.observed_at < 1e12
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ReceiverRuntime:
    generation: ProcessGeneration
    cli_pid: int
    cli_started_at: int
    desktop_pid: int
    desktop_started_at: int
    # Registration version, CLI file version, desktop file version.
    versions: tuple[str, str, str]

    def __post_init__(self) -> None:
        if (
            any(
                type(v) is not int or v <= 0
                for v in (
                    self.cli_pid,
                    self.cli_started_at,
                    self.desktop_pid,
                    self.desktop_started_at,
                )
            )
            or len(self.versions) != 3
            or any(not identifier(v, 80) for v in self.versions)
        ):
            raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)


@dataclass(frozen=True)
class ReceiverSnapshot:
    peer: PeerDescriptor
    runtime: ReceiverRuntime
    permission: PermissionObservation

    @property
    def identity(self) -> ReceiverIdentity:
        return ReceiverIdentity(
            self.peer.actor_id, self.peer.native_id, self.peer.project_id, self.runtime.generation
        )


@dataclass(frozen=True)
class JoinCandidate:
    candidate_id: str
    peer: PeerDescriptor
    observed_at: float
    receiver: ReceiverSnapshot | None = None

    def fresh(self, now: float) -> bool:
        return (
            self.observed_at <= now < self.observed_at + (PEER_TTL if self.receiver else JOIN_TTL)
        )


@dataclass(frozen=True)
class MemberApproval:
    member_id: str
    revision: int
    peer: PeerDescriptor
    decision_id: str
    decided_at: float
    enabled: bool
    versions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not native_uuid(self.member_id)
            or not native_uuid(self.decision_id)
            or type(self.revision) is not int
            or self.revision < 1
            or type(self.enabled) is not bool
            or type(self.decided_at) not in (int, float)
            or not 0 < self.decided_at < 1e12
            or len(self.versions) != (3 if self.peer.endpoint == "claude" else 0)
            or any(not identifier(v, 80) for v in self.versions)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)

    def accepts(self, candidate: JoinCandidate) -> bool:
        return (
            self.enabled
            and self.peer.same_identity(candidate.peer)
            and self.versions == (candidate.receiver.runtime.versions if candidate.receiver else ())
        )


@dataclass(frozen=True)
class JoinPreview:
    preview_id: str
    candidate: JoinCandidate
    previous_revision: int
    expires_at: float


@dataclass(frozen=True)
class BindingPreview:
    preview_id: str
    codex: MemberApproval
    claude: MemberApproval
    receiver: ReceiverSnapshot
    previous_revision: int
    expires_at: float
