from dataclasses import dataclass, replace
from enum import StrEnum

from .models import NativeIdentity, ProjectKey, ReviewRequest


class TitleState(StrEnum):
    KNOWN = "known"
    UNNAMED = "unnamed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class GateContext:
    project: ProjectKey
    identity: NativeIdentity | None
    title_state: TitleState
    title: str | None
    # Supplied by the installation scope, not inferred from a broken index.
    enabled_scope: bool = True


@dataclass(frozen=True)
class PeerTitles:
    endpoint: str
    titles: tuple[str, ...]
    identity: NativeIdentity | None = None


@dataclass(frozen=True)
class ExcludedCandidate:
    left: NativeIdentity
    right: NativeIdentity
    title: str

    def matches(self, identity: NativeIdentity, peer: NativeIdentity | None, title: str) -> bool:
        return title.strip() == self.title.strip() and (
            (identity == self.left and peer == self.right)
            or (identity == self.right and peer == self.left)
        )


@dataclass(frozen=True)
class GateProject:
    project: ProjectKey
    related: tuple[NativeIdentity, ...] = ()
    peers: tuple[PeerTitles, ...] = ()
    inventory_complete: bool = False
    excluded: tuple[ExcludedCandidate, ...] = ()


@dataclass(frozen=True)
class GateSnapshot:
    store_id: str
    generation: int
    expires_at: float
    projects: tuple[GateProject, ...]
    reconciling: tuple[ProjectKey, ...] = ()
    format_version: int = 1
    published_at: float = 0.0


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str


def review_projects(
    projects: tuple[GateProject, ...], requests: tuple[ReviewRequest, ...]
) -> tuple[GateProject, ...]:
    """A recorded choice alone cannot establish a native binding or received history."""
    by_project = {item.project: item for item in projects}
    for request in requests:
        old = by_project.get(request.project, GateProject(request.project))
        by_project[request.project] = replace(
            old, related=tuple(dict.fromkeys((*old.related, *request.subjects)))
        )
    return tuple(by_project[key] for key in sorted(by_project))


def evaluate_gate(
    context: GateContext, snapshot: GateSnapshot | None, *, now: float, store_id: str
) -> GateDecision:
    """Related/uncertain contexts stay blocked; P1 never declares a target synced."""
    if not context.enabled_scope:
        return GateDecision(True, "scope_disabled")
    if snapshot is None or snapshot.store_id != store_id or snapshot.format_version != 1:
        return GateDecision(False, "index_unknown")
    if snapshot.expires_at <= now or now < snapshot.published_at:
        return GateDecision(False, "index_stale")
    if context.project in snapshot.reconciling:
        return GateDecision(False, "state_reconciling")
    project = next((p for p in snapshot.projects if p.project == context.project), None)
    if project is None:
        # An installed scope cannot become unrelated merely by missing from an index.
        return GateDecision(False, "project_unknown")
    if context.identity is None or context.title_state == TitleState.UNKNOWN:
        return GateDecision(False, "identity_or_title_unknown")
    for known in project.related:
        if (known.endpoint, known.session_id) == (
            context.identity.endpoint,
            context.identity.session_id,
        ):
            reason = "continuation_not_enabled" if known == context.identity else "target_changed"
            return GateDecision(False, reason)
    if not project.inventory_complete:
        return GateDecision(False, "inventory_unknown")
    if context.title_state == TitleState.UNNAMED:
        return GateDecision(True, "unrelated")
    if context.title is None or not context.title.strip():
        return GateDecision(False, "title_unknown")
    for peer in project.peers:
        if peer.endpoint != context.identity.endpoint:
            if context.title.strip() in (title.strip() for title in peer.titles):
                if any(
                    candidate.matches(context.identity, peer.identity, context.title)
                    for candidate in project.excluded
                ):
                    continue
                return GateDecision(False, "pairing_pending")
    return GateDecision(True, "unrelated")
