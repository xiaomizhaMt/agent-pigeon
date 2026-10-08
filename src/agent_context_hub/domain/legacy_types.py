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


@dataclass(frozen=True)
class LegacyBinding:
    pair_id: str
    left: NativeIdentity
    right: NativeIdentity
    proposal: bool
    desktop_id: str | None = None
    configuration: str | None = None
    guard_revision: int = 0


def binding_desktop(binding: LegacyBinding, configuration: str) -> str | None:
    return binding.desktop_id if binding.configuration == configuration else None


def blocking_pairs(
    bindings: tuple[LegacyBinding, ...],
    identity: NativeIdentity,
    desktop_id: str | None,
    configuration: str,
    unbound_desktops: tuple[str, ...] = (),
) -> tuple[str, ...]:
    result = []
    for item in bindings:
        if item.proposal:
            continue
        known = binding_desktop(item, configuration)
        exact = any(
            (m.endpoint, m.session_id) == (identity.endpoint, identity.session_id)
            for m in (item.left, item.right)
        )
        possible = identity.endpoint == "claude" and (
            known is None
            or known == desktop_id
            or desktop_id is None
            and known not in unbound_desktops
        )
        if exact or possible:
            result.append(item.pair_id)
    return tuple(sorted(set(result)))
