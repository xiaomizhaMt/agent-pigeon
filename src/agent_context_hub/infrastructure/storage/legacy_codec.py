import sqlite3

from pydantic import TypeAdapter

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.legacy import (
    GuardAssociation,
    LegacyBinding,
    legacy,
    pristine_proposal,
)
from agent_context_hub.domain.sync import Pair

from .sync_codec import decode

ASSOCIATION = TypeAdapter(GuardAssociation)


def association(raw: str) -> GuardAssociation:
    value = decode(ASSOCIATION, raw)
    if value.format_version != 1 or value.revision < 1:
        raise HubError(ErrorCode.STORAGE_CORRUPT)
    return value


def bindings(db: sqlite3.Connection, pairs: tuple[Pair, ...]) -> tuple[LegacyBinding, ...]:
    result = []
    for pair in pairs:
        if not legacy(pair):
            continue
        history = any(
            db.execute(sql, (pair.pair_id,)).fetchone()
            for sql in (
                "SELECT 1 FROM sync_deliveries WHERE pair_id=? LIMIT 1",
                "SELECT 1 FROM sync_receipts WHERE pair_id=? LIMIT 1",
                "SELECT 1 FROM sync_decisions WHERE subject=? LIMIT 1",
            )
        )
        row = db.execute(
            "SELECT payload FROM legacy_guard_associations WHERE pair_id=?", (pair.pair_id,)
        ).fetchone()
        guard = association(row[0]) if row else None
        member = pair.left if pair.left.identity.endpoint == "claude" else pair.right
        if guard is not None and (
            guard.pair_id != pair.pair_id
            or guard.identity != member.identity
            or guard.source_key != member.source_key
            or guard.generation != member.generation
        ):
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        result.append(
            LegacyBinding(
                pair.pair_id,
                pair.left.identity,
                pair.right.identity,
                pristine_proposal(pair, history=history),
                guard.desktop_id if guard and guard.valid else None,
                guard.configuration if guard else None,
                guard.revision if guard else 0,
            )
        )
    return tuple(result)
