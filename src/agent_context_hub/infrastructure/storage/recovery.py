import json
from dataclasses import asdict, replace

from pydantic import TypeAdapter

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.recovery import NativeRecovery, OriginAlias
from agent_context_hub.domain.sync import Delivery, Pair, SyncDecision

from .sqlite import SqliteState
from .sync_codec import DELIVERY, PAIR, decode, encode

RECOVERY = TypeAdapter(NativeRecovery)


def payload(value: NativeRecovery) -> str:
    return json.dumps(asdict(value), ensure_ascii=False, allow_nan=False)


class SqliteRecovery:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    def _get(self, recovery_id: str) -> NativeRecovery:
        row = (
            self.state._db()
            .execute("SELECT payload FROM native_recoveries WHERE recovery_id=?", (recovery_id,))
            .fetchone()
        )
        if row is None:
            raise HubError(ErrorCode.NOT_FOUND)
        value = decode(RECOVERY, row[0])
        if value.format_version != 1:
            raise HubError(ErrorCode.STORAGE_CORRUPT)
        return value

    async def get(self, recovery_id: str) -> NativeRecovery:
        return await self.state._run(lambda: self._get(recovery_id))

    async def plans(self, pair_id: str) -> tuple[NativeRecovery, ...]:
        return await self.state._run(
            lambda: tuple(
                decode(RECOVERY, r[0])
                for r in self.state._db().execute(
                    "SELECT payload FROM native_recoveries WHERE pair_id=? ORDER BY rowid",
                    (pair_id,),
                )
            )
        )

    async def save(self, plan: NativeRecovery, expected: int | None) -> None:
        def write() -> None:
            db = self.state._db()
            row = db.execute(
                "SELECT revision FROM native_recoveries WHERE recovery_id=?", (plan.recovery_id,)
            ).fetchone()
            if (row[0] if row else None) != expected:
                raise HubError(ErrorCode.STALE_DECISION)
            if expected is not None:
                old = self._get(plan.recovery_id)
                if (
                    replace(
                        old,
                        revision=plan.revision,
                        state=plan.state,
                        choice=plan.choice,
                        decided_revision=plan.decided_revision,
                        selected_order=plan.selected_order,
                    )
                    != plan
                ):
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
            db.execute(
                "INSERT INTO native_recoveries VALUES(?,?,?,?) ON CONFLICT(recovery_id) "
                "DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                (plan.recovery_id, plan.pair_id, plan.revision, payload(plan)),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))

    async def aliases(
        self, pair_id: str, source_key: str, generation: str
    ) -> tuple[OriginAlias, ...]:
        return await self.state._run(
            lambda: tuple(
                OriginAlias(*row)
                for row in self.state._db().execute(
                    "SELECT origin,canonical FROM origin_aliases WHERE pair_id=? AND source_key=? "
                    "AND source_generation=? ORDER BY origin",
                    (pair_id, source_key, generation),
                )
            )
        )

    async def apply(
        self,
        plan: NativeRecovery,
        expected: int,
        pair: Pair,
        expected_pair: int,
        retired: tuple[Delivery, ...],
        decision: SyncDecision,
    ) -> None:
        def write() -> None:
            db = self.state._db()
            old_plan = self._get(plan.recovery_id)
            row = db.execute(
                "SELECT payload FROM sync_pairs WHERE pair_id=?", (pair.pair_id,)
            ).fetchone()
            if row is None:
                raise HubError(ErrorCode.NOT_FOUND)
            old_pair = decode(PAIR, row[0])
            if old_plan.revision != expected or old_pair.revision != expected_pair:
                raise HubError(ErrorCode.STALE_DECISION)
            if (
                old_plan.state != "proposed"
                or plan.state != "accepted"
                or plan.choice != "adopt_log"
                or replace(
                    old_plan,
                    revision=plan.revision,
                    state=plan.state,
                    choice=plan.choice,
                    decided_revision=plan.decided_revision,
                    selected_order=plan.selected_order,
                )
                != plan
                or pair.claude_desktop_id != old_pair.claude_desktop_id
                or pair.member(plan.side).identity != plan.proposed.identity
            ):
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            other_side = "right" if plan.side == "left" else "left"
            if pair.member(other_side) != plan.other:
                raise HubError(ErrorCode.STORAGE_CORRUPT)
            for record in db.execute(
                "SELECT payload FROM sync_pairs WHERE pair_id<>?", (pair.pair_id,)
            ):
                other = decode(PAIR, record[0])
                if other.state != "rejected" and any(
                    m.identity == plan.proposed.identity for m in (other.left, other.right)
                ):
                    raise HubError(ErrorCode.STALE_DECISION)
            for batch in retired:
                row = db.execute(
                    "SELECT payload FROM sync_deliveries WHERE delivery_id=?", (batch.delivery_id,)
                ).fetchone()
                if row is None:
                    raise HubError(ErrorCode.STALE_DECISION)
                previous = decode(DELIVERY, row[0])
                if (
                    previous.pair_id != pair.pair_id
                    or previous.side != plan.side
                    or previous.status in ("confirmed", "superseded")
                    or batch.superseded_by != plan.recovery_id
                    or replace(
                        previous,
                        status="superseded",
                        superseded_by=plan.recovery_id,
                        format_version=3,
                        revision=previous.revision + 1,
                    )
                    != batch
                ):
                    raise HubError(ErrorCode.STALE_DECISION)
                db.execute(
                    "UPDATE sync_deliveries SET revision=?,payload=? WHERE delivery_id=?",
                    (batch.revision, encode(batch), batch.delivery_id),
                )
            if {d.delivery_id for d in retired} != set(plan.pending_deliveries):
                raise HubError(ErrorCode.STALE_DECISION)
            for alias in plan.aliases:
                db.execute(
                    "INSERT INTO origin_aliases VALUES(?,?,?,?,?,?)",
                    (
                        pair.pair_id,
                        plan.proposed.source_key,
                        plan.proposed.generation,
                        alias.origin,
                        alias.canonical,
                        plan.recovery_id,
                    ),
                )
            db.execute(
                "UPDATE sync_pairs SET revision=?,payload=? WHERE pair_id=?",
                (pair.revision, encode(pair), pair.pair_id),
            )
            db.execute(
                "UPDATE native_recoveries SET revision=?,payload=? WHERE recovery_id=?",
                (plan.revision, payload(plan), plan.recovery_id),
            )
            db.execute(
                "INSERT INTO sync_decisions VALUES(?,?,?,?,?,?,?)",
                (
                    decision.subject,
                    decision.revision,
                    decision.kind,
                    decision.choice,
                    decision.decided_at,
                    decision.channel,
                    None,
                ),
            )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))
