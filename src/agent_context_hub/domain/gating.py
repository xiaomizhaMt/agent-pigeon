from dataclasses import dataclass, replace

from .inventory_types import (
    ExcludedCandidate as ExcludedCandidate,
)
from .inventory_types import (
    HookScope,
    InventoryMember,
    InventoryRead,
    same_scopes,
)
from .inventory_types import (
    TitleState as TitleState,
)
from .legacy_types import LegacyBinding, binding_desktop, blocking_pairs
from .models import NativeIdentity, ProjectKey, ReviewRequest
from .projects import ClientProject
from .relevance import classify_inventory


@dataclass(frozen=True)
class GateContext:
    project: ProjectKey
    identity: NativeIdentity | None
    title_state: TitleState
    title: str | None
    # Supplied by the installation scope, not inferred from a broken index.
    enabled_scope: bool = True
    desktop_id: str | None = None
    client_project: ClientProject | None = None
    native_scopes: tuple[HookScope, ...] = ()
    legacy_configuration: str = ""
    unbound_desktops: tuple[str, ...] = ()


@dataclass(frozen=True)
class PeerTitles:
    endpoint: str
    titles: tuple[str, ...]
    identity: NativeIdentity | None = None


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
    inventory: InventoryRead | None = None
    native_scopes: tuple[HookScope, ...] = ()
    legacy_bindings: tuple[LegacyBinding, ...] = ()
    legacy_configuration: str = ""


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str
    legacy_pair_ids: tuple[str, ...] = ()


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
    if (
        snapshot is None
        or snapshot.store_id != store_id
        or snapshot.format_version not in (1, 2, 3, 4)
    ):
        return GateDecision(False, "index_unknown")
    if snapshot.expires_at <= now or now < snapshot.published_at:
        return GateDecision(False, "index_stale")
    if (
        context.project in snapshot.reconciling
        or ProjectKey("legacy-guards") in snapshot.reconciling
    ):
        return GateDecision(False, "state_reconciling")
    if snapshot.format_version >= 3 and not same_scopes(
        context.native_scopes, snapshot.native_scopes
    ):
        return GateDecision(False, "index_scope_changed")
    if snapshot.format_version == 4:
        if context.legacy_configuration != snapshot.legacy_configuration:
            return GateDecision(False, "index_scope_changed")
        if context.identity is not None:
            blocked = blocking_pairs(
                snapshot.legacy_bindings,
                context.identity,
                context.desktop_id,
                snapshot.legacy_configuration,
                context.unbound_desktops,
            )
            if blocked:
                return GateDecision(False, "legacy_pair_unresolved", blocked)
            for item in snapshot.legacy_bindings:
                if item.proposal and (
                    context.identity in (item.left, item.right)
                    or context.desktop_id is not None
                    and context.desktop_id == binding_desktop(item, snapshot.legacy_configuration)
                ):
                    return GateDecision(False, "pairing_pending")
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
    if project is None and snapshot.format_version not in (3, 4):
        # An installed scope cannot become unrelated merely by missing from an index.
        return GateDecision(False, "project_unknown")
    if context.identity is None or context.title_state == TitleState.UNKNOWN:
        return GateDecision(False, "identity_or_title_unknown")
    for known in () if project is None else project.related:
        if (known.endpoint, known.session_id) == (
            context.identity.endpoint,
            context.identity.session_id,
        ):
            reason = "continuation_not_enabled" if known == context.identity else "target_changed"
            return GateDecision(False, reason)
    if snapshot.format_version in (3, 4):
        if context.client_project is None:
            return GateDecision(False, "candidate_unverified")
        # Preserve the legacy-pair guard; inventory relevance cannot prove that
        # a new Claude log is unrelated to an unmapped old desktop task.
        if (
            snapshot.format_version == 3
            and context.identity.endpoint == "claude"
            and any(
                len(p.related_desktops) < sum(i.endpoint == "claude" for i in p.related)
                for p in snapshot.projects
            )
        ):
            return GateDecision(False, "runtime_identity_required")
        decision = classify_inventory(
            InventoryMember(
                context.identity, context.title, context.title_state, context.client_project
            ),
            snapshot.inventory or InventoryRead((), False),
            snapshot.native_scopes,
            tuple(e for p in snapshot.projects for e in p.excluded),
        )
        return GateDecision(decision.kind == "unrelated", decision.reason)
    if project is None:
        return GateDecision(False, "project_unknown")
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
    return context.project != installed_scope and unbound_identity(
        context, snapshot, now=now, store_id=store_id
    )


def unbound_identity(
    context: GateContext,
    snapshot: GateSnapshot | None,
    *,
    now: float,
    store_id: str,
) -> bool:
    """Prove only absence of a binding, never project membership or permission to submit."""
    if (
        context.identity is None
        or snapshot is None
        or snapshot.format_version not in (2, 3, 4)
        or snapshot.store_id != store_id
        or not snapshot.published_at <= now < snapshot.expires_at
        or snapshot.reconciling
    ):
        return False
    if snapshot.format_version >= 3 and not same_scopes(
        context.native_scopes, snapshot.native_scopes
    ):
        return False
    if snapshot.format_version == 4 and (
        context.legacy_configuration != snapshot.legacy_configuration
        or blocking_pairs(
            snapshot.legacy_bindings,
            context.identity,
            context.desktop_id,
            snapshot.legacy_configuration,
            context.unbound_desktops,
        )
    ):
        return False
    if snapshot.format_version == 4 and any(
        item.proposal
        and (
            context.identity in (item.left, item.right)
            or context.desktop_id is not None
            and context.desktop_id == binding_desktop(item, snapshot.legacy_configuration)
        )
        for item in snapshot.legacy_bindings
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
            and (
                snapshot.format_version < 4
                or any(d not in context.unbound_desktops for d in project.related_desktops)
            )
            or context.desktop_id in project.related_desktops
            or snapshot.format_version < 4
            and len(project.related_desktops) < sum(i.endpoint == "claude" for i in project.related)
        ):
            return False
    return True
