from dataclasses import dataclass

from .projects import ClientProject
from .sync import BoundSource


@dataclass(frozen=True)
class OriginAlias:
    origin: str
    canonical: str


@dataclass(frozen=True)
class NativeRecovery:
    recovery_id: str
    pair_id: str
    pair_revision: int
    side: str
    old: BoundSource
    proposed: BoundSource
    project: ClientProject
    observation_id: str
    aliases: tuple[OriginAlias, ...]
    pending_deliveries: tuple[str, ...]
    created_at: float
    expires_at: float
    old_snapshot: str | None = None
    other: BoundSource | None = None
    order_required: bool = False
    selected_order: str | None = None
    revision: int = 1
    state: str = "proposed"
    choice: str | None = None
    decided_revision: int | None = None
    format_version: int = 1
