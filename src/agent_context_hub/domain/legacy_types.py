"""Old bindings stay paused; a guard association is never delivery authorization."""

from dataclasses import dataclass

from .models import NativeIdentity


@dataclass(frozen=True)
class GuardAssociation:
    pair_id: str
    identity: NativeIdentity
    source_key: str
    generation: str
    desktop_id: str
    configuration: str
    evidence_sha256: str
    observed_at: float
    revision: int = 1
    format_version: int = 1
    valid: bool = True






