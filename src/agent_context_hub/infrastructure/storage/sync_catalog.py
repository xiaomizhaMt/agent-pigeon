"""One transaction records evidence, batch coverage and logical coverage together."""

import json
from dataclasses import asdict, replace

from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.legacy import desktop, terminal
from agent_context_hub.domain.sync import Delivery, NativeReceipt, Pair, SyncDecision

from .legacy_codec import association
from .sqlite import SqliteState
from .sync_codec import DELIVERY, PAIR, RECEIPT, decode, encode


class SqliteSync:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    def _pair(self, pair_id: str) -> Pair:
        row = (
            self.state._db()
            .execute("SELECT payload FROM sync_pairs WHERE pair_id=?", (pair_id,))
            .fetchone()
        )
        if row is None:
            raise HubError(ErrorCode.NOT_FOUND)
        return decode(PAIR, row[0])

    def _delivery(self, delivery_id: str) -> Delivery:
        row = (
            self.state._db()
            .execute("SELECT payload FROM sync_deliveries WHERE delivery_id=?", (delivery_id,))
            .fetchone()
        )
        if row is None:
            raise HubError(ErrorCode.NOT_FOUND)
        return decode(DELIVERY, row[0])

    async def pairs(self) -> tuple[Pair, ...]:
        return await self.state._run(
            lambda: tuple(
                decode(PAIR, r[0])
                for r in self.state._db().execute("SELECT payload FROM sync_pairs ORDER BY rowid")
            )
        )

    async def pair(self, pair_id: str) -> Pair:
        return await self.state._run(lambda: self._pair(pair_id))

    async def deliveries(self, pair_id: str) -> tuple[Delivery, ...]:
        return await self.state._run(
            lambda: tuple(
                decode(DELIVERY, r[0])
                for r in self.state._db().execute(
                    "SELECT payload FROM sync_deliveries WHERE pair_id=? ORDER BY rowid", (pair_id,)
                )
            )
        )

    async def delivery(self, delivery_id: str) -> Delivery:
        return await self.state._run(lambda: self._delivery(delivery_id))

    async def receipts(self, pair_id: str) -> tuple[NativeReceipt, ...]:
        return await self.state._run(
            lambda: tuple(
                decode(RECEIPT, r[0])
                for r in self.state._db().execute(
                    "SELECT payload FROM sync_receipts WHERE pair_id=? ORDER BY rowid", (pair_id,)
                )
            )
        )

    async def save(
        self,
        pair: Pair,
        expected_pair: int | None,
        *,
        delivery: Delivery | None = None,
        expected_delivery: int | None = None,
        receipts: tuple[NativeReceipt, ...] = (),
        decision: SyncDecision | None = None,
    ) -> None:
        def write() -> None:
            db = self.state._db()
            if decision is not None:
                db.execute(
                    "INSERT INTO sync_decisions VALUES(?,?,?,?,?,?,?)",
                    (
                        decision.subject,
                        decision.revision,
                        decision.kind,
                        decision.choice,
                        decision.decided_at,
                        decision.channel,
                        None
                        if decision.project_scope is None
                        else json.dumps(asdict(decision.project_scope), ensure_ascii=False),
                    ),
                )
            old = db.execute(
                "SELECT revision FROM sync_pairs WHERE pair_id=?", (pair.pair_id,)
            ).fetchone()
            if (None if old is None else old[0]) != expected_pair:
                raise HubError(ErrorCode.STALE_DECISION)
            if desktop(pair) is not None and not terminal(pair):
                for row in db.execute(
                    "SELECT payload FROM sync_pairs WHERE pair_id<>?", (pair.pair_id,)
                ):
                    existing = decode(PAIR, row[0])
                    guard_row = db.execute(
                        "SELECT payload FROM legacy_guard_associations WHERE pair_id=?",
                        (existing.pair_id,),
                    ).fetchone()
                    claimed = desktop(existing) or (
                        association(guard_row[0]).desktop_id if guard_row else None
                    )
                    if existing.state not in ("rejected", "retired") and claimed == desktop(pair):
                        raise HubError(ErrorCode.STALE_DECISION)
            if expected_pair is None:
                # A native identity cannot silently join a second active/proposed pair.
                for row in db.execute("SELECT payload FROM sync_pairs"):
                    existing = decode(PAIR, row[0])
                    if existing.state not in ("rejected", "retired") and any(
                        (a.identity.endpoint, a.identity.session_id)
                        == (b.identity.endpoint, b.identity.session_id)
                        for a in (existing.left, existing.right)
                        for b in (pair.left, pair.right)
                    ):
                        raise HubError(ErrorCode.STALE_DECISION)
            db.execute(
                "INSERT INTO sync_pairs VALUES(?,?,?) ON CONFLICT(pair_id) "
                "DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                (pair.pair_id, pair.revision, encode(pair)),
            )
            if delivery is not None:
                row = db.execute(
                    "SELECT revision FROM sync_deliveries WHERE delivery_id=?",
                    (delivery.delivery_id,),
                ).fetchone()
                if (
                    None if row is None else row[0]
                ) != expected_delivery or delivery.pair_id != pair.pair_id:
                    raise HubError(ErrorCode.STALE_DECISION)
                if row is not None:
                    previous = self._delivery(delivery.delivery_id)
                    if (
                        previous.target,
                        previous.target_snapshot,
                        previous.target_generation,
                        previous.items,
                        previous.body,
                        previous.chunks,
                        previous.logical_revision,
                        previous.item_spans,
                        previous.exclusions,
                        previous.transform_version,
                    ) != (
                        delivery.target,
                        delivery.target_snapshot,
                        delivery.target_generation,
                        delivery.items,
                        delivery.body,
                        delivery.chunks,
                        delivery.logical_revision,
                        delivery.item_spans,
                        delivery.exclusions,
                        delivery.transform_version,
                    ):
                        raise HubError(ErrorCode.STORAGE_CORRUPT)
                db.execute(
                    "INSERT INTO sync_deliveries VALUES(?,?,?,?) ON CONFLICT(delivery_id) "
                    "DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                    (delivery.delivery_id, delivery.pair_id, delivery.revision, encode(delivery)),
                )
            for receipt in receipts:
                previous_receipt = db.execute(
                    "SELECT payload FROM sync_receipts WHERE evidence_id=?", (receipt.evidence_id,)
                ).fetchone()
                encoded = encode(receipt)
                if previous_receipt and previous_receipt[0] != encoded:
                    raise HubError(ErrorCode.STORAGE_CORRUPT)
                db.execute(
                    "INSERT OR IGNORE INTO sync_receipts VALUES(?,?,?,?)",
                    (receipt.evidence_id, receipt.delivery_id, pair.pair_id, encoded),
                )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))

    async def recover(self) -> None:
        def write() -> None:
            db = self.state._db()
            for row in db.execute("SELECT payload FROM sync_deliveries").fetchall():
                value = decode(DELIVERY, row[0])
                if value.status in ("offered", "receiving"):
                    value = replace(value, status="delivery_unknown", revision=value.revision + 1)
                    db.execute(
                        "UPDATE sync_deliveries SET revision=?,payload=? WHERE delivery_id=?",
                        (value.revision, encode(value), value.delivery_id),
                    )

        await self.state._run(lambda: self.state._transaction(self.state._view().generation, write))
