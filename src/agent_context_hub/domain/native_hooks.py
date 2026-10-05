"""Native hook observations are identity evidence, never body receipts."""

from dataclasses import dataclass

from .errors import ErrorCode, HubError
from .gating import TitleState
from .models import NativeIdentity, ProjectKey, SourceSession
from .projects import ClientProject


@dataclass(frozen=True)
class HookScope:
    scope_id: str
    endpoint: str
    project: ProjectKey
    identities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not self.scope_id
            or len(self.scope_id) > 128
            or self.endpoint not in ("codex", "claude")
            or not self.project
            or any(not value or len(value) > 512 for value in self.identities)
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class HookEvent:
    event_id: str
    scope_id: str
    endpoint: str
    session_id: str
    transcript_path: str
    desktop_id: str | None = None
    log_id: str | None = None
    event_name: str = "UserPromptSubmit"

    def __post_init__(self) -> None:
        if (
            self.endpoint not in ("codex", "claude")
            or self.event_name != "UserPromptSubmit"
            or not self.event_id
            or not self.session_id
            or not self.transcript_path
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class CurrentClient:
    identity: NativeIdentity
    project: ClientProject
    title: str | None
    title_state: TitleState
    source: SourceSession | None = None


@dataclass(frozen=True)
class HookObservation:
    observation_id: str
    instance_id: str
    scope_id: str
    endpoint: str
    native_id: str
    desktop_id: str | None
    source_key: str
    source_generation: str | None
    snapshot: str | None
    workspace_key: str | None
    observed_at: float
    transcript_path: str = ""
    format_version: int = 1


@dataclass(frozen=True)
class HookAuthorization:
    authorization_id: str
    instance_id: str
    pair_id: str
    purpose: str
    target_side: str
    observation_id: str
    target: NativeIdentity
    target_generation: str
    claude_desktop_id: str
    claude_native_id: str
    issued_at: float
    expires_at: float
    format_version: int = 1


@dataclass(frozen=True)
class HookReply:
    allowed: bool
    reason: str
    open_panel: bool = False
    pair_id: str | None = None
    delivery_id: str | None = None
    target_session: str | None = None
    body_receipt: bool = False
    # Version used for this blocked decision: delivery when present, otherwise pair.
    # This is observational UI metadata, never authority to approve or receive.
    subject_revision: int | None = None
