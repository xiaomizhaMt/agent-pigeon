"""A bounded client inventory is separate from the set of selected archives."""

from dataclasses import replace

from .gating import GateProject, PeerTitles, TitleState
from .inventory_types import (
    InventoryMember as InventoryMember,
)
from .inventory_types import (
    InventoryRead as InventoryRead,
)
from .inventory_types import (
    inventory_scope as inventory_scope,
)
from .models import ProjectKey
from .projects import matching_projects


def inventory_projects(value: InventoryRead) -> tuple[GateProject, ...]:
    complete = (
        value.complete
        and not value.issues
        and all(
            m.identity is not None
            and m.project.kind != "unknown"
            and m.title_state != TitleState.UNKNOWN
            for m in value.members
        )
    )
    result: dict[ProjectKey, GateProject] = {}
    for member in value.members:
        scope = inventory_scope(member.project)
        if scope is None:
            continue
        peers = tuple(
            PeerTitles(m.endpoint, (m.title,), m.identity)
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
