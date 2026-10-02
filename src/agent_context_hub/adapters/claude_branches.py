"""Normalize native message fragments without merging distinct user continuations.

Membership is based on native IDs and parent edges, never text similarity or timestamps.
The result is a set of inspectable candidates, not proof of the client's active branch.
"""

from collections import defaultdict

from agent_context_hub.domain.archive import BranchView, RecordInfo
from agent_context_hub.domain.models import RecordKind as K


def grouped_branches(records: tuple[RecordInfo, ...]) -> tuple[BranchView, ...]:
    indexed = {r.ordinal: r for r in records if r.native_id is not None}
    by_id: dict[str, list[RecordInfo]] = defaultdict(list)
    for record in indexed.values():
        if record.native_id is not None:
            by_id[record.native_id].append(record)
    roots = {ordinal: ordinal for ordinal in indexed}

    def parent(record: RecordInfo) -> RecordInfo | None:
        options = by_id.get(record.parent_id or "", [])
        if len(options) == 1 and options[0].ordinal < record.ordinal:
            return options[0]
        return None

    def find(ordinal: int) -> int:
        path = []
        while roots[ordinal] != ordinal:
            path.append(ordinal)
            ordinal = roots[ordinal]
        for item in path:
            roots[item] = ordinal
        return ordinal

    def join(first: int, second: int) -> None:
        roots[find(first)] = find(second)

    context_kinds = {K.CONFIGURATION, K.METADATA, K.BLOCKED_INPUT, K.COMPACTION}
    children: dict[int, list[RecordInfo]] = defaultdict(list)
    messages: dict[tuple[str | None, str, bool], list[RecordInfo]] = defaultdict(list)
    declared_calls: dict[tuple[str | None, bool, str], set[int]] = defaultdict(set)
    for record in indexed.values():
        previous = parent(record)
        if previous is not None:
            children[previous.ordinal].append(record)
        if record.message_role == "assistant" and record.message_id:
            messages[(record.native_session_id, record.message_id, record.sidechain)].append(record)
        for part in record.parts:
            if part.kind == K.TOOL_CALL and part.call_id:
                declared_calls[(record.native_session_id, record.sidechain, part.call_id)].add(
                    record.ordinal
                )
    for fragments in messages.values():
        first = fragments[0]
        fragment_ordinals = {r.ordinal for r in fragments}
        members = set(fragment_ordinals)
        # Streaming execution can insert results/context before the next message fragment.
        # Follow only children of known members; do not rescan the entire file per message.
        pending = list(fragment_ordinals)
        while pending:
            for record in children.get(pending.pop(), ()):
                if record.ordinal in members or (record.native_session_id, record.sidechain) != (
                    first.native_session_id,
                    first.sidechain,
                ):
                    continue
                is_context = bool(record.parts) and all(
                    p.kind in context_kinds for p in record.parts
                )
                call_ids = {p.call_id for p in record.parts if p.call_id is not None}
                is_result = (
                    record.message_role == "user"
                    and bool(call_ids)
                    and all(p.kind == K.TOOL_RESULT for p in record.parts)
                )
                if is_result:
                    # Preserve the unique-call guard, including reused IDs elsewhere.
                    is_result = all(
                        (
                            declared := declared_calls.get(
                                (record.native_session_id, record.sidechain, call_id)
                            )
                        )
                        and declared <= fragment_ordinals
                        for call_id in call_ids
                    )
                if is_context or is_result:
                    members.add(record.ordinal)
                    pending.append(record.ordinal)
        member_ids = {indexed[i].native_id for i in members}
        external = {indexed[i].parent_id for i in members if indexed[i].parent_id not in member_ids}
        # Reused message IDs on incompatible user paths must not collapse those paths.
        if len(external) != 1 or any(
            indexed[i].parent_id and parent(indexed[i]) is None for i in members
        ):
            continue
        for ordinal in members:
            join(ordinal, first.ordinal)

    calls: dict[tuple[str | None, bool, str], set[int]] = defaultdict(set)
    for record in indexed.values():
        for part in record.parts:
            if part.kind == K.TOOL_CALL and part.call_id:
                calls[(record.native_session_id, record.sidechain, part.call_id)].add(
                    find(record.ordinal)
                )
    results: dict[int, int] = {}
    for record in indexed.values():
        if (
            record.message_role != "user"
            or not record.parts
            or any(p.kind != K.TOOL_RESULT for p in record.parts)
        ):
            continue
        call_ids = {p.call_id for p in record.parts if p.call_id is not None}
        owners = [
            calls.get((record.native_session_id, record.sidechain, call_id), set())
            for call_id in call_ids
        ]
        if not owners or any(len(owner) != 1 for owner in owners):
            continue
        targets = set.union(*owners)
        if len(targets) == 1:
            results[record.ordinal] = targets.pop()

    def linked_result(ordinal: int, target: int) -> bool:
        visited: set[int] = set()
        while ordinal not in visited:
            visited.add(ordinal)
            previous = parent(indexed[ordinal])
            if previous is None or previous.sidechain != indexed[ordinal].sidechain:
                return False
            if find(previous.ordinal) == find(target):
                return True
            if results.get(previous.ordinal) != target:
                return False
            ordinal = previous.ordinal
        return False

    for ordinal, target in results.items():
        if linked_result(ordinal, target):
            join(ordinal, target)

    # Known non-work events are context on a path, not new independent work branches.
    globals_ = {r.ordinal for r in records if r.native_id is None}
    for record in indexed.values():
        if record.parts and all(p.kind in context_kinds for p in record.parts):
            previous = parent(record)
            if previous and previous.sidechain == record.sidechain:
                join(record.ordinal, previous.ordinal)
            elif record.parent_id is None and all(p.kind != K.COMPACTION for p in record.parts):
                globals_.add(record.ordinal)

    groups: dict[int, set[int]] = defaultdict(set)
    for ordinal in indexed:
        if ordinal not in globals_:
            groups[find(ordinal)].add(ordinal)
    parents: dict[int, set[int]] = {group: set() for group in groups}
    for group, members in groups.items():
        for ordinal in members:
            previous = parent(indexed[ordinal])
            if previous and previous.sidechain == indexed[ordinal].sidechain:
                other = find(previous.ordinal)
                if other != group and other in groups:
                    parents[group].add(other)
    has_child = set().union(*parents.values()) if parents else set()
    branches = []
    for leaf in sorted(set(groups) - has_child, key=lambda item: max(groups[item])):
        chain = set(globals_)
        current = leaf
        visited: set[int] = set()
        ambiguous = False
        while current not in visited:
            visited.add(current)
            chain.update(groups[current])
            if len(parents[current]) > 1:
                ambiguous = True
                break
            if not parents[current]:
                break
            current = next(iter(parents[current]))
        else:
            ambiguous = True
        leaf_record = indexed[max(groups[leaf])]
        status = "ambiguous" if ambiguous else "sidechain" if leaf_record.sidechain else "candidate"
        branches.append(BranchView(f"leaf-{leaf_record.ordinal}", tuple(sorted(chain)), status))
    return tuple(branches)
