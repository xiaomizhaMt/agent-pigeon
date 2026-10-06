"""Pure relevance classification: unknown facts never become absence evidence."""

from .inventory_types import (
    CandidateProblem,
    ExcludedCandidate,
    HookScope,
    InventoryDecision,
    InventoryMember,
    InventoryRead,
    TitleState,
    inventory_scope,
)
from .projects import matching_projects


def possible_scope(member: InventoryMember, scopes: tuple[HookScope, ...]) -> bool:
    for scope in scopes:
        if scope.endpoint != member.endpoint:
            continue
        if scope.identities and member.actor is not None and member.actor not in scope.identities:
            continue
        if (
            member.fields_trusted
            and member.project.kind != "unknown"
            and inventory_scope(member.project) != scope.project
        ):
            continue
        return True
    return False


def _enumerated(read: InventoryRead, endpoint: str, scopes: tuple[HookScope, ...]) -> bool:
    enabled = tuple(s for s in scopes if s.endpoint == endpoint)
    if not enabled:
        return True
    good = tuple(c for c in read.coverage if c.endpoint == endpoint and c.complete and not c.issues)
    if any(not c.identities for c in good):
        return True
    if any(not s.identities for s in enabled):
        return False
    observed = {i for c in good for i in c.identities}
    return all(i in observed for s in enabled for i in s.identities)


def _same_actor(left: InventoryMember, right: InventoryMember) -> bool:
    return left.endpoint == right.endpoint and (
        left.identity is not None
        and left.identity == right.identity
        or left.actor is not None
        and left.actor == right.actor
    )


def _problem(member: InventoryMember, code: str) -> CandidateProblem:
    fields = []
    if member.identity is None or member.identity_issue or not member.fields_trusted:
        fields.append("identity")
    if member.title_state == TitleState.UNKNOWN:
        fields.append("title")
    if member.project.kind == "unknown":
        fields.append("project")
    return CandidateProblem(
        member.endpoint,
        code,
        member.identity,
        member.actor,
        member.title,
        member.title_state,
        member.project.kind,
        member.project.name,
        tuple(fields),
    )


def _irrelevant(
    member: InventoryMember,
    current: InventoryMember,
    scopes: tuple[HookScope, ...],
    excluded: tuple[ExcludedCandidate, ...],
) -> bool:
    if not possible_scope(member, scopes):
        return True
    if not member.fields_trusted:
        return False
    if member.title_state == TitleState.UNNAMED:
        return True
    if (
        member.title_state == TitleState.KNOWN
        and member.title is not None
        and member.title.strip() != (current.title or "").strip()
    ):
        return True
    if member.project.kind != "unknown" and not matching_projects(current.project, member.project):
        return True
    return (
        current.identity is not None
        and member.identity is not None
        and member.identity_issue is None
        and any({e.left, e.right} == {current.identity, member.identity} for e in excluded)
    )


def _groups(members: tuple[InventoryMember, ...]) -> tuple[tuple[InventoryMember, ...], ...]:
    roots = list(range(len(members)))
    keys: dict[tuple[str, str, str], int] = {}

    def root(i: int) -> int:
        while roots[i] != i:
            roots[i] = roots[roots[i]]
            i = roots[i]
        return i

    for i, member in enumerate(members):
        identities = []
        if member.identity:
            identities.append((member.endpoint, "native", member.identity.session_id))
        if member.actor:
            identities.append((member.endpoint, "actor", member.actor))
        for key in identities:
            if key in keys:
                roots[root(i)] = root(keys[key])
            else:
                keys[key] = i
    groups: dict[int, list[InventoryMember]] = {}
    for i, member in enumerate(members):
        groups.setdefault(root(i), []).append(member)
    return tuple(tuple(group) for group in groups.values())


def classify_inventory(
    current: InventoryMember,
    read: InventoryRead,
    scopes: tuple[HookScope, ...],
    excluded: tuple[ExcludedCandidate, ...] = (),
) -> InventoryDecision:
    if current.identity is None or current.identity_issue or not current.fields_trusted:
        return InventoryDecision(
            "unverified",
            "candidate_unverified",
            problems=(_problem(current, "current_identity_unknown"),),
        )
    if current.project.kind == "unknown":
        return InventoryDecision(
            "unverified",
            "client_project_unknown",
            problems=(_problem(current, "current_project_unknown"),),
        )
    if current.title_state == TitleState.UNKNOWN:
        return InventoryDecision(
            "unverified", "title_unknown", problems=(_problem(current, "current_title_unknown"),)
        )
    if current.title_state == TitleState.UNNAMED:
        return InventoryDecision("unrelated", "unrelated")
    if not current.title or not current.title.strip():
        return InventoryDecision("unverified", "title_unknown")
    if read.format_version != 2:
        return InventoryDecision("unavailable", "index_unavailable")
    own = current.endpoint
    peer = "claude" if own == "codex" else "codex"
    own_full = _enumerated(read, own, scopes)
    current_rows = tuple(m for m in read.members if _same_actor(m, current))
    if own_full and not current_rows:
        return InventoryDecision(
            "unverified",
            "candidate_unverified",
            problems=(_problem(current, "current_missing_from_inventory"),),
        )
    for row in current_rows:
        if (
            row.identity is not None
            and row.identity != current.identity
            or row.identity_issue in ("identity_metadata_conflict", "inventory_record_changed")
            or row.fields_trusted
            and (
                row.title_state != TitleState.UNKNOWN
                and (
                    row.title_state != current.title_state
                    or (row.title or "").strip() != current.title.strip()
                )
                or row.project.kind != "unknown"
                and row.project != current.project
            )
        ):
            return InventoryDecision(
                "unverified",
                "candidate_unverified",
                problems=(_problem(row, "current_inventory_conflict"),),
            )
    groups = _groups(read.members)
    current_duplicates = tuple(
        m for g in groups if len(g) > 1 and any(_same_actor(m, current) for m in g) for m in g
    )
    if current_duplicates:
        return InventoryDecision(
            "unverified",
            "candidate_unverified",
            problems=tuple(_problem(m, "duplicate_inventory_identity") for m in current_duplicates),
        )

    def relevant(endpoint: str) -> tuple[tuple[InventoryMember, ...], tuple[CandidateProblem, ...]]:
        members: list[InventoryMember] = []
        problems: list[CandidateProblem] = []
        for group in groups:
            if group[0].endpoint != endpoint:
                continue
            # A duplicate group is excluded only when every independently credible
            # row proves irrelevance; rejection cannot resolve an identity conflict.
            reject = () if len(group) > 1 else excluded
            if all(_irrelevant(m, current, scopes, reject) for m in group):
                continue
            if len(group) > 1:
                problems.extend(_problem(m, "duplicate_inventory_identity") for m in group)
                continue
            member = group[0]
            if (
                member.identity is None
                or member.identity_issue
                or not member.fields_trusted
                or member.title_state != TitleState.KNOWN
                or member.project.kind == "unknown"
            ):
                problems.append(_problem(member, "candidate_fields_unknown"))
            else:
                members.append(member)
        return tuple(members), tuple(problems)

    if not _enumerated(read, peer, scopes):
        issues = tuple(code for c in read.coverage if c.endpoint == peer for code in c.issues)
        reason = (
            "inventory_timeout"
            if "inventory_timeout" in issues
            else peer + "_inventory_unavailable"
        )
        return InventoryDecision("unavailable", reason, problems=(CandidateProblem(peer, reason),))
    peers, problems = relevant(peer)
    if problems:
        return InventoryDecision("unverified", "candidate_unverified", problems=problems)
    if not peers:
        return InventoryDecision("unrelated", "unrelated")
    if len(peers) > 1:
        return InventoryDecision(
            "ambiguous",
            "client_project_ambiguous",
            peers,
            tuple(_problem(m, "multiple_same_title_members") for m in peers),
        )
    if not own_full:
        return InventoryDecision(
            "unverified",
            "candidate_unverified",
            problems=(CandidateProblem(own, own + "_inventory_unavailable"),),
        )
    own_members, problems = relevant(own)
    if problems:
        return InventoryDecision("unverified", "candidate_unverified", problems=problems)
    if len(own_members) != 1:
        return InventoryDecision(
            "ambiguous",
            "client_project_ambiguous",
            peers,
            tuple(_problem(m, "multiple_same_title_members") for m in own_members),
        )
    return InventoryDecision("unique", "pairing_pending", peers)
