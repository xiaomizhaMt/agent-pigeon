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
    desktop_id: str | None = None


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
    related_desktops: tuple[str, ...] = ()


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
    if snapshot is None or snapshot.store_id != store_id or snapshot.format_version not in (1, 2):
        return GateDecision(False, "index_unknown")
    if snapshot.expires_at <= now or now < snapshot.published_at:
        return GateDecision(False, "index_stale")
    if context.project in snapshot.reconciling:
        return GateDecision(False, "state_reconciling")
    if context.desktop_id is not None and context.identity is not None:
        desktop_related = tuple(
            p for p in snapshot.projects if context.desktop_id in p.related_desktops
        )
        if desktop_related and not any(
            (known.endpoint, known.session_id)
            == (context.identity.endpoint, context.identity.session_id)
            for p in desktop_related
            for known in p.related
        ):
            return GateDecision(False, "runtime_identity_changed")
    if context.identity is not None:
        related_scopes = {
            candidate.project
            for candidate in snapshot.projects
            for known in candidate.related
            if (known.endpoint, known.session_id)
            == (context.identity.endpoint, context.identity.session_id)
        }
        if related_scopes and context.project not in related_scopes:
            return GateDecision(False, "target_changed")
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


def unbound_outside_scope(
    context: GateContext,
    installed_scope: ProjectKey,
    snapshot: GateSnapshot | None,
    *,
    now: float,
    store_id: str,
) -> bool:
    """A fresh binding index can exclude a known different project without a title scan."""
    if (
        context.project == installed_scope
        or context.identity is None
        or snapshot is None
        or snapshot.format_version != 2
        or snapshot.store_id != store_id
        or not snapshot.published_at <= now < snapshot.expires_at
        or snapshot.reconciling
    ):
        return False
    for project in snapshot.projects:
        if any(
            (known.endpoint, known.session_id)
            == (context.identity.endpoint, context.identity.session_id)
            for known in project.related
        ):
            return False
        if context.identity.endpoint == "claude" and (
            context.desktop_id is None
            or context.desktop_id in project.related_desktops
            or len(project.related_desktops) < sum(i.endpoint == "claude" for i in project.related)
        ):
            return False
    return True
