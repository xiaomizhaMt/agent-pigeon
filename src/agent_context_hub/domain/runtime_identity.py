"""Desktop identity is distinct from a log incarnation; P3 never migrates either."""

from dataclasses import dataclass

from .errors import ErrorCode, HubError
from .models import NativeIdentity

PURPOSES = ("bind", "prepare", "ack")
LEGACY_PURPOSES = ("capacity", "offer", "read")


@dataclass(frozen=True)
class RuntimeProbe:
    probe_id: str
    pair_id: str
    purpose: str
    instance_id: str
    source_key: str
    source_generation: str
    target: NativeIdentity
    snapshot: str
    after_byte: int
    created_at: float
    expires_at: float
    command: str
    prompt: str
    reply: str
    output: str
    revision: int = 1
    state: str = "issued"
    desktop_id: str | None = None
    log_id: str | None = None
    format_version: int = 1

    def __post_init__(self) -> None:
        if (
            self.purpose not in (*PURPOSES, *LEGACY_PURPOSES)
            or self.state not in ("issued", "reported", "used")
            or self.revision < 1
            or self.after_byte < 0
            or self.expires_at <= self.created_at
            or any(
                v is not None and (not v or len(v) > 512) for v in (self.desktop_id, self.log_id)
            )
        ):
            raise HubError(ErrorCode.INVALID_INPUT)


@dataclass(frozen=True)
class ProbeEvidence:
    probe_id: str
    origins: frozenset[str]


@dataclass(frozen=True)
class RuntimeAuthorization:
    probe_id: str
    desktop_id: str
