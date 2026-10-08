import json
from dataclasses import asdict, replace

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.legacy import (
    GuardAssociation,
    LegacyBinding,
    desktop,
    legacy,
    terminal,
)
from agent_context_hub.domain.sync import Pair, Retirement

from .legacy_codec import association, bindings
from .sqlite import SqliteState
from .sync_codec import DELIVERY, PAIR, decode, encode


class SqliteLegacy:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    def _pairs(self) -> tuple[Pair, ...]:
        return tuple(
            decode(PAIR, r[0])
            for r in self.state._db().execute("SELECT payload FROM sync_pairs ORDER BY rowid")
        )

    def _associations(self) -> tuple[GuardAssociation, ...]:
        return tuple(
            association(r[0])
            for r in self.state._db().execute(
                "SELECT payload FROM legacy_guard_associations ORDER BY rowid"
            )
        )

    async def bindings(self) -> tuple[LegacyBinding, ...]:
        return await self.state._run(lambda: bindings(self.state._db(), self._pairs()))

    async def associations(self) -> tuple[GuardAssociation, ...]:
        return await self.state._run(self._associations)

    async def associate(self, value: GuardAssociation, pair_revision: int) -> GuardAssociation:
        def write() -> GuardAssociation:
            pairs, guards = self._pairs(), self._associations()
            pair = next((p for p in pairs if p.pair_id == value.pair_id), None)
            if pair is None or pair.revision != pair_revision or not legacy(pair):
                raise HubError(ErrorCode.STALE_DECISION)
            member = pair.left if pair.left.identity.endpoint == "claude" else pair.right
            if (member.identity, member.source_key, member.generation) != (
                value.identity,
                value.source_key,
                value.generation,
            ):
                raise HubError(ErrorCode.TARGET_CHANGED)
            old = next((g for g in guards if g.pair_id == pair.pair_id), None)
            if old and old.desktop_id != value.desktop_id:
                raise HubError(ErrorCode.RUNTIME_IDENTITY_UNVERIFIED)
            for other in pairs:
                if terminal(other) or other.pair_id == pair.pair_id:
                    continue
                known = desktop(other)
                other_member = (
                    other.left if other.left.identity.endpoint == "claude" else other.right
                )
                previous = next((g for g in guards if g.pair_id == other.pair_id), None)
                if (
                    known == value.desktop_id
                    or previous
                    and previous.desktop_id == value.desktop_id
                    or other_member.identity == value.identity
                ):
                    raise HubError(ErrorCode.PROJECT_AMBIGUOUS)
            if old and old.valid and old.configuration == value.configuration:
                return old
            updated = replace(value, revision=old.revision + 1 if old else 1)
            self.state._db().execute(
                "INSERT INTO legacy_guard_associations VALUES(?,?,?) ON CONFLICT(pair_id) "
                "DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                (updated.pair_id, updated.revision, json.dumps(asdict(updated), allow_nan=False)),
            )
            return updated

        return await self.state._run(
            lambda: self.state._transaction(self.state._view().generation, write)
        )

    async def invalidate(self, pair_id: str, revision: int) -> None:
        def write() -> None:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM legacy_guard_associations WHERE pair_id=?", (pair_id,)
                )
                .fetchone()
            )
            if row is None:
                return
            old = association(row[0])
            if old.revision != revision:
                raise HubError(ErrorCode.STALE_DECISION)
            if old.valid:
                updated = replace(old, valid=False, revision=old.revision + 1)
                self.state._db().execute(
                    "UPDATE legacy_guard_associations SET revision=?,payload=? WHERE pair_id=?",
                    (updated.revision, json.dumps(asdict(updated), allow_nan=False), pair_id),
                )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))

    async def retire(self, pair_id: str, revision: int, guard_revision: int, now: float) -> Pair:
        def write() -> Pair:
            db = self.state._db()
            pair = next((p for p in self._pairs() if p.pair_id == pair_id), None)
            if pair is None:
                raise HubError(ErrorCode.NOT_FOUND)
            if pair.state == "retired":
                saved = pair.retirement
                if saved and (saved.displayed_revision, saved.guard_revision) == (
                    revision,
                    guard_revision,
                ):
                    return pair
                raise HubError(ErrorCode.STALE_DECISION)
            facts = next((b for b in bindings(db, (pair,)) if b.pair_id == pair_id), None)
            if pair.revision != revision or facts is None or facts.guard_revision != guard_revision:
                raise HubError(ErrorCode.STALE_DECISION)
            if facts.proposal or pair.state != "active":
                raise HubError(ErrorCode.INVALID_INPUT)
            updated = replace(
                pair,
                state="retired",
                format_version=8,
                revision=revision + 1,
                retirement=Retirement(revision, guard_revision, now),
            )
            for identifier, raw in db.execute(
                "SELECT delivery_id,payload FROM sync_deliveries WHERE pair_id=?", (pair_id,)
            ).fetchall():
                batch = decode(DELIVERY, raw)
                if batch.status not in ("confirmed", "superseded", "cancelled"):
                    batch = replace(
                        batch,
                        status="cancelled",
                        issue="legacy_pair_retired",
                        format_version=5,
                        revision=batch.revision + 1,
                    )
                    db.execute(
                        "UPDATE sync_deliveries SET revision=?,payload=? WHERE delivery_id=?",
                        (batch.revision, encode(batch), identifier),
                    )
            db.execute(
                "UPDATE sync_pairs SET revision=?,payload=? WHERE pair_id=?",
                (updated.revision, encode(updated), pair_id),
            )
            db.execute(
                "INSERT INTO sync_decisions VALUES(?,?,?,?,?,?,?)",
                (pair_id, revision, "legacy_retirement", "retire", now, "panel", None),
            )
            return updated

        return await self.state._run(
            lambda: self.state._transaction(self.state._view().generation, write)
        )
