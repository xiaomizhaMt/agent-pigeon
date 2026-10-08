"""Old bindings stay paused; a guard association is never delivery authorization."""

from .legacy_types import (
    GuardAssociation as GuardAssociation,
)
from .legacy_types import (
    LegacyBinding as LegacyBinding,
)
from .legacy_types import (
    binding_desktop as binding_desktop,
)
from .legacy_types import (
    blocking_pairs as blocking_pairs,
)
from .sync import Pair


def desktop(pair: Pair) -> str | None:
    project = pair.left_project if pair.left.identity.endpoint == "claude" else pair.right_project
    return pair.claude_desktop_id or (project.desktop_id if project else None)


def terminal(pair: Pair) -> bool:
    return pair.state in ("rejected", "retired")


def legacy(pair: Pair) -> bool:
    return not terminal(pair) and desktop(pair) is None


def same_sources(previous: Pair, current: Pair) -> bool:
    for old in (previous.left, previous.right):
        new = next(
            (
                b
                for b in (current.left, current.right)
                if b.identity.endpoint == old.identity.endpoint
            ),
            None,
        )
        if new is None or (old.identity, old.source_key, old.generation) != (
            new.identity,
            new.source_key,
            new.generation,
        ):
            return False
        anchors = {(a.ordinal, a.sha256) for a in new.anchors}
        if not all((a.ordinal, a.sha256) in anchors for a in old.anchors):
            return False
        if old.workspace_key is not None and new.workspace_key != old.workspace_key:
            return False
    return True


def pristine_proposal(pair: Pair, *, history: bool) -> bool:
    return (
        pair.state == "proposed"
        and pair.mode is None
        and pair.decision is None
        and pair.decided_revision is None
        and not pair.timeline
        and not history
    )
