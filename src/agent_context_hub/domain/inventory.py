"""A bounded client inventory is separate from the set of selected archives."""

from dataclasses import dataclass, replace

from .gating import GateProject, PeerTitles, TitleState
from .models import NativeIdentity, ProjectKey
from .projects import ClientProject, matching_projects


@dataclass(frozen=True)
class InventoryMember:
    identity: NativeIdentity
    title: str | None
    title_state: TitleState
    project: ClientProject


@dataclass(frozen=True)
class InventoryRead:
    members: tuple[InventoryMember, ...]
    complete: bool
    issues: tuple[str, ...] = ()


def inventory_scope(project: ClientProject) -> ProjectKey | None:
    if project.kind == "project" and project.directory is not None:
        return ProjectKey("client-folder:" + project.directory)
    if project.kind == "projectless":
        return ProjectKey("client-projectless")
    return None


def inventory_projects(value: InventoryRead) -> tuple[GateProject, ...]:
    complete = (
        value.complete
        and not value.issues
        and all(
            m.project.kind != "unknown" and m.title_state != TitleState.UNKNOWN
            for m in value.members
        )
    )
    result: dict[ProjectKey, GateProject] = {}
    for member in value.members:
        scope = inventory_scope(member.project)
        if scope is None:
            continue
        peers = tuple(
            PeerTitles(m.identity.endpoint, (m.title,), m.identity)
            for m in value.members
            if m.title is not None
            and m.title_state == TitleState.KNOWN
            and matching_projects(member.project, m.project)
        )
        result[scope] = GateProject(scope, peers=peers, inventory_complete=complete)
    return tuple(result.values())


def merge_inventory(
    bound: tuple[GateProject, ...],
    inventory: tuple[GateProject, ...],
    fresh: bool,
) -> tuple[GateProject, ...]:
    result = {
        p.project: replace(p, inventory_complete=p.inventory_complete and fresh) for p in inventory
    }
    for current in bound:
        observed = result.get(current.project)
        result[current.project] = (
            current
            if observed is None
            else replace(
                observed,
                related=current.related,
                excluded=current.excluded,
                related_desktops=current.related_desktops,
                inventory_complete=observed.inventory_complete
                and len(current.related_desktops)
                >= sum(i.endpoint == "claude" for i in current.related),
                peers=tuple(dict.fromkeys((*observed.peers, *current.peers))),
            )
        )
    return tuple(result.values())
