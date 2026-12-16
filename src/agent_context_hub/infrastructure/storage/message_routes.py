"""Transactional task admission, accounting, immutable replies and at-most-once delivery."""

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from agent_context_hub.application.message_route_ports import (
    TERMINAL,
    TaskPageSelector,
    TaskViewSnapshot,
)
from agent_context_hub.domain.human_messages import HumanCursor, HumanEvent
from agent_context_hub.domain.message_routes import (
    CallerOrigin,
    ChainOrigin,
    ReplyGroup,
    ReplyNotice,
    RouteError,
    RouteSession,
    RouteTask,
)

from . import human_budget
from .sqlite import SqliteState

TASK = TypeAdapter(RouteTask)
GROUP = TypeAdapter(ReplyGroup)
NOTICE = TypeAdapter(ReplyNotice)
# Include unknown and every non-terminal predecessor when checking ordering.
_ACTIVE = "state NOT IN (" + ",".join("?" for _ in TERMINAL) + ")"
_FINAL_STATES = tuple(sorted(TERMINAL))


def encode(value: RouteTask | ReplyGroup | ReplyNotice) -> str:
    return json.dumps(asdict(value), ensure_ascii=False, separators=(",", ":"))


def task_value(raw: str) -> RouteTask:
    try:
        return TASK.validate_json(raw, strict=True, extra="forbid")
    except ValidationError, ValueError, TypeError:
        raise RouteError("storage_corrupt") from None


@contextmanager
def transaction(
    connection: sqlite3.Connection, *, write: bool = True
) -> Iterator[sqlite3.Connection]:
    connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


class SqliteMessageRoutes:
    def __init__(self, state: SqliteState) -> None:
        self.state = state

    @staticmethod
    def _get(db: sqlite3.Connection, request_id: str) -> RouteTask:
        row = db.execute(
            "SELECT payload FROM messaging_tasks_v2 WHERE request_id=?", (request_id,)
        ).fetchone()
        if row is None:
            raise RouteError("not_found")
        return task_value(row[0])

    @staticmethod
    def _put(db: sqlite3.Connection, value: RouteTask) -> RouteTask:
        next_value = replace(value, revision=value.revision + 1)
        row = db.execute(
            "UPDATE messaging_tasks_v2 SET revision=?,state=?,permit_id=?,payload=? "
            "WHERE request_id=? AND revision=?",
            (
                next_value.revision,
                next_value.state,
                next_value.permit_id,
                encode(next_value),
                next_value.request_id,
                value.revision,
            ),
        )
        if row.rowcount != 1:
            raise RouteError("revision_conflict")
        return next_value

    async def find(self, sender: str, key: str, fingerprint: str) -> RouteTask | None:
        def operation() -> RouteTask | None:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM messaging_tasks_v2 WHERE sender_id=? AND request_key=?",
                    (sender, key),
                )
                .fetchone()
            )
            if row is None:
                return None
            task = task_value(row[0])
            if task.fingerprint != fingerprint:
                raise RouteError("request_key_conflict")
            return task

        return await self.state._run(operation)

    async def get(self, request_id: str) -> RouteTask:
        return await self.state._run(lambda: self._get(self.state._db(), request_id))

    async def tasks(
        self, *, active: bool = False, receiver: str | None = None
    ) -> tuple[RouteTask, ...]:
        sql = "SELECT payload FROM messaging_tasks_v2 WHERE " + (_ACTIVE if active else "1")
        args = _FINAL_STATES if active else ()
        if receiver is not None:
            sql += " AND receiver_id=?"
            args += (receiver,)
        return await self.state._run(
            lambda: tuple(
                task_value(row[0])
                for row in self.state._db().execute(sql + " ORDER BY sequence", args)
            )
        )

    @staticmethod
    def _page(
        db: sqlite3.Connection, query: TaskPageSelector
    ) -> tuple[list[RouteTask], str | None]:
        keys = db.execute(
            "SELECT request_id,revision FROM messaging_tasks_v2 "
            "WHERE (:receiver IS NULL OR receiver_id=:receiver) "
            "AND (:state IS NULL OR state=:state) AND (:chain IS NULL OR chain_id=:chain) "
            "AND (:mode IS NULL OR json_extract(payload,'$.mode')=:mode) ORDER BY sequence",
            dict(
                receiver=query.receiver_id, state=query.state, chain=query.chain_id, mode=query.mode
            ),
        ).fetchall()
        selected, cursor = query.select(keys)
        if not selected:
            return [], cursor
        ids = [rid for rid, _ in selected]
        marks = ",".join("?" for _ in ids)
        page = [
            task_value(raw)
            for (raw,) in db.execute(
                "SELECT payload FROM messaging_tasks_v2 "
                f"WHERE request_id IN ({marks}) ORDER BY sequence", ids,
            )
        ]
        if [(t.request_id, t.revision) for t in page] != selected:
            raise RouteError("storage_corrupt")
        return page, cursor

    @staticmethod
    def _related(db: sqlite3.Connection, page: list[RouteTask]) -> tuple[RouteTask, ...]:
        """Include off-page queue entries, unknown barriers and referenced origins."""
        if not page:
            return ()
        receivers = {t.receiver.session_id for t in page}
        origins = {rid for t in page for rid in t.origin_candidates}
        sql = (
            "SELECT payload FROM messaging_tasks_v2 WHERE "
            "(receiver_id IN (SELECT value FROM json_each(?)) AND "
            f"(state='unknown' OR (permit_id IS NULL AND {_ACTIVE}))) "
            "OR request_id IN (SELECT value FROM json_each(?)) ORDER BY sequence"
        )
        args = (json.dumps(sorted(receivers)), *_FINAL_STATES, json.dumps(sorted(origins)))
        return tuple(task_value(raw) for (raw,) in db.execute(sql, args))

    async def task_view_snapshot(
        self, select: TaskPageSelector | RouteTask
    ) -> TaskViewSnapshot:
        def read() -> TaskViewSnapshot:
            with transaction(self.state._db(), write=False) as db:
                if isinstance(select, RouteTask):
                    page, cursor = [select], None
                else:
                    page, cursor = self._page(db, select)
                related = self._related(db, page)
                chain_ids = {t.chain_id for t in page if t.chain_id is not None}
                group_ids = {t.reply_group_id for t in page if t.reply_group_id is not None}
                chains = self._chains(db, chain_ids)
                notices: dict[tuple[str, str], tuple[str, str]] = {}
                reads: dict[tuple[str, str], str] = {}
                replies: dict[str, ReplyGroup] = {}
                if group_ids:
                    marks = ",".join("?" for _ in group_ids)
                    keys = tuple(group_ids)
                    for gid, raw in db.execute(
                        "SELECT reply_group_id,payload FROM messaging_reply_groups "
                        f"WHERE reply_group_id IN ({marks})", keys,
                    ):
                        replies[gid] = GROUP.validate_json(raw, strict=True, extra="forbid")
                    if len(group_ids) != len(replies):
                        raise RouteError("not_found")
                    for raw, in db.execute(
                        "SELECT payload FROM messaging_notifications "
                        f"WHERE reply_group_id IN ({marks}) ORDER BY rowid", keys,
                    ):
                        notice = NOTICE.validate_json(raw, strict=True, extra="forbid")
                        notices.setdefault(
                            (notice.reply_group_id, notice.recipient.session_id),
                            (notice.notification_id, notice.state),
                        )
                    # A group can be shared across senders. A notice or a panel read
                    # must never stand in for this sender's own tool access.
                    for gid, sid, progress in db.execute(
                        "SELECT DISTINCT g.reply_group_id,t.sender_id,CASE "
                        "WHEN r.completed_at IS NOT NULL THEN 'complete' "
                        "WHEN r.partial_at IS NOT NULL THEN 'partial' "
                        "WHEN g.rowid>b.group_rowid THEN 'unread' ELSE 'untracked' END "
                        "FROM messaging_reply_groups g "
                        "JOIN messaging_reply_members m ON g.reply_group_id=m.reply_group_id "
                        "JOIN messaging_tasks_v2 t ON t.request_id=m.request_id "
                        "LEFT JOIN messaging_reply_reads r ON r.reply_group_id=g.reply_group_id "
                        "AND r.session_id=t.sender_id "
                        "LEFT JOIN messaging_reply_read_baseline b ON b.id=1 "
                        f"WHERE g.reply_group_id IN ({marks}) AND t.state<>'abandoned'", keys,
                    ):
                        reads[gid, sid] = progress
                return TaskViewSnapshot(related, page, cursor, notices, reads, replies, chains)

        return await self.state._run(read)

    async def chain_origin(self, caller: CallerOrigin, human_id: str) -> ChainOrigin:
        def operation() -> ChainOrigin:
            db = self.state._db()
            if caller.kind in ("human", "automatic") and not caller.parent_ids:
                if not caller.root_id or caller.input_hashes or caller.wake_inputs:
                    raise RouteError("origin_chain_unverified")
                return ChainOrigin(human_id, caller.session.session_id, caller.root_id)
            chains: set[str] = set()
            parents: list[str] = []
            if not caller.parent_ids or len(caller.parent_ids) != len(caller.input_hashes):
                raise RouteError("origin_chain_unverified")
            wakes = {value.notification_id: value for value in caller.wake_inputs}
            if (
                len(wakes) != len(caller.wake_inputs)
                or not set(wakes).issubset(caller.parent_ids)
                or wakes and (caller.kind != "notification" or caller.session.endpoint != "claude")
            ):
                raise RouteError("origin_chain_unverified")
            for position, (rid, body_hash) in enumerate(
                zip(caller.parent_ids, caller.input_hashes, strict=True)
            ):
                if caller.kind == "notification":
                    record = db.execute(
                        "SELECT payload FROM messaging_notifications WHERE notification_id=?",
                        (rid,),
                    ).fetchone()
                    if record is None:
                        raise RouteError("origin_chain_unverified")
                    notice = NOTICE.validate_json(record[0], strict=True, extra="forbid")
                    if (
                        notice.recipient.session_id != caller.session.session_id
                        or notice.recipient.generation != caller.session.generation
                        or notice.permit_id is None
                    ):
                        raise RouteError("origin_chain_unverified")
                    wake = wakes.get(rid)
                    if wake is None:
                        if (
                            notice.delivery_channel != "peer"
                            or notice.envelope.body_sha256 != body_hash
                        ):
                            raise RouteError("origin_chain_unverified")
                    elif (
                        notice.delivery_channel != "claude_hook"
                        or wake.permit_id != notice.permit_id
                        or notice.wake_body_sha256 != body_hash or wake.body_sha256 != body_hash
                        or notice.exit_reported_at is None or notice.permit_at is None
                        or wake.received_at + 0.001 < notice.permit_at
                        or wake.received_at > notice.exit_reported_at + 60
                        or notice.receiver_result != ("write_unconfirmed", None)
                    ):
                        raise RouteError("origin_chain_unverified")
                    chains.update(notice.chain_ids)
                    parents.extend(notice.request_ids)
                elif caller.kind == "peer":
                    task = self._get(db, rid)
                    if ("desktop_relay_v1" in task.anchor or "trajectory" in task.anchor) and (
                        len(caller.peer_item_ids) != len(caller.parent_ids)
                        or caller.peer_item_ids[position] != task.native_input
                        or caller.turn_id != task.native_round
                    ):
                        raise RouteError("origin_chain_unverified")
                    if (
                        task.receiver.session_id != caller.session.session_id
                        or task.receiver.generation != caller.session.generation
                        or task.envelope.body_sha256 != body_hash
                        or task.permit_id is None
                        or task.chain_id is None
                    ):
                        raise RouteError("origin_chain_unverified")
                    chains.add(task.chain_id)
                    parents.append(rid)
                else:
                    raise RouteError("origin_chain_unverified")
            if len(chains) != 1:
                raise RouteError("origin_chain_ambiguous", tuple(sorted(set(parents))))
            cid = next(iter(chains))
            row = db.execute(
                "SELECT root_session,root_turn FROM messaging_chains WHERE chain_id=?", (cid,)
            ).fetchone()
            if row is None:
                raise RouteError("origin_chain_unverified")
            return ChainOrigin(cid, row[0], row[1], tuple(sorted(set(parents))))

        return await self.state._run(operation)

    async def admit(self, task: RouteTask, chain: ChainOrigin | None) -> RouteTask:
        def operation() -> RouteTask:
            with transaction(self.state._db()) as db:
                old = db.execute(
                    "SELECT payload FROM messaging_tasks_v2 WHERE sender_id=? AND request_key=?",
                    (task.sender.session_id, task.request_key),
                ).fetchone()
                if old is not None:
                    previous = task_value(old[0])
                    if previous.fingerprint != task.fingerprint:
                        raise RouteError("request_key_conflict")
                    return previous
                if chain is None:
                    value = replace(
                        task,
                        chain_id=None,
                        state="blocked",
                        budget_reserved=False,
                        reason="origin_chain_ambiguous",
                    )
                else:
                    # Schema 011 requires a historical limit value. Admission only reads the epoch.
                    db.execute(
                        "INSERT OR IGNORE INTO messaging_chains"
                        "(chain_id,root_session,root_turn,dispatch_limit) VALUES(?,?,?,12)",
                        (chain.chain_id, chain.root_session, chain.root_turn),
                    )
                    (epoch,) = db.execute(
                        "SELECT budget_epoch FROM messaging_chains WHERE chain_id=?",
                        (chain.chain_id,),
                    ).fetchone()
                    value = replace(
                        task, budget_reserved=True, budget_epoch=epoch, state="queued", reason=None
                    )
                    self._budget(db, value, "reserve", 1)
                inserted = db.execute(
                    "INSERT INTO messaging_tasks_v2"
                    "(request_id,sender_id,request_key,receiver_id,chain_id,"
                    "revision,state,payload) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        value.request_id,
                        value.sender.session_id,
                        value.request_key,
                        value.receiver.session_id,
                        value.chain_id,
                        value.revision,
                        value.state,
                        encode(value),
                    ),
                )
                value = replace(value, sequence=int(inserted.lastrowid or 0))
                db.execute(
                    "UPDATE messaging_tasks_v2 SET payload=? WHERE request_id=?",
                    (encode(value), value.request_id),
                )
                human_budget.enroll(db, value)
                return value

        return await self.state._run(operation)

    @staticmethod
    def _budget(db: sqlite3.Connection, task: RouteTask, kind: str, amount: int) -> None:
        human_budget.budget_event(db, task, kind, amount)

    async def update(self, task: RouteTask) -> RouteTask:
        return await self.state._run(lambda: self._put(self.state._db(), task))

    async def permit(
        self, task: RouteTask, permit_id: str, now: float, anchor: dict[str, object],
        *, deadline: float | None = None, execution_owner: str | None = None,
    ) -> RouteTask:
        def operation() -> RouteTask:
            with transaction(self.state._db()) as db:
                old = self._get(db, task.request_id)
                if old.revision != task.revision:
                    raise RouteError("revision_conflict")
                epoch = db.execute(
                    "SELECT budget_epoch FROM messaging_chains WHERE chain_id=?", (old.chain_id,)
                ).fetchone()
                if epoch is None or epoch[0] != old.budget_epoch:
                    raise RouteError("revision_conflict")
                if (
                    old.permit_id is not None
                    or not old.budget_reserved
                    or old.state not in ("queued", "waking", "blocked")
                ):
                    raise RouteError("permit_unavailable")
                if db.execute(
                    "SELECT 1 FROM messaging_tasks_v2 WHERE receiver_id=? AND state='delivering'",
                    (old.receiver.session_id,),
                ).fetchone():
                    raise RouteError("receiver_writing")
                if deadline is not None and time.monotonic() >= deadline:
                    raise RouteError("receiver_claim_expired")
                self._budget(db, old, "consume", 1)
                return self._put(
                    db,
                    replace(
                        old,
                        permit_id=permit_id,
                        permit_at=now,
                        state="delivering",
                        reason=None,
                        anchor=anchor,
                        budget_reserved=False,
                        execution_owner=execution_owner,
                    ),
                )

        return await self.state._run(operation)

    async def action(self, request_id: str, revision: int, action: str) -> RouteTask:
        def operation() -> RouteTask:
            with transaction(self.state._db()) as db:
                value = self._get(db, request_id)
                if value.revision != revision:
                    raise RouteError("revision_conflict")
                if action == "cancel":
                    if value.permit_id is not None or value.state in ("cancelled", "abandoned"):
                        raise RouteError("already_submitted")
                    if value.budget_reserved:
                        self._budget(db, value, "release", 1)
                    return self._put(
                        db,
                        replace(
                            value, state="cancelled", reason="user_cancelled", budget_reserved=False
                        ),
                    )
                if (
                    action != "abandon"
                    or value.permit_id is None
                    or value.reply_group_id
                    or value.state in ("cancelled", "abandoned", "not_sent")
                ):
                    raise RouteError("invalid_action")
                return self._put(db, replace(value, state="abandoned", reason="user_abandoned"))

        return await self.state._run(operation)

    async def abandon_sender(self, sender: RouteSession, request_id: str) -> RouteTask:
        def operation() -> RouteTask:
            with transaction(self.state._db()) as db:
                value = self._get(db, request_id)
                if value.sender.session_id != sender.session_id:
                    raise RouteError("receipt_not_owned")
                if value.state == "abandoned" and value.reason == "sender_abandoned":
                    return value  # A lost HTTP response never repeats the action.
                if (
                    value.state != "unknown" or value.permit_id is None
                    or value.reply_group_id is not None
                ):
                    raise RouteError("sender_abandon_requires_unknown")
                # Keep the original permit, evidence, request key and usage count.
                return self._put(db, replace(value, state="abandoned", reason="sender_abandoned"))

        return await self.state._run(operation)

    @classmethod
    def _chains(
        cls, db: sqlite3.Connection, ids: set[str] | None = None
    ) -> dict[str, dict[str, object]]:
        if ids is not None and not ids:
            return {}
        # Group once, including chains whose tasks are all terminal or absent.
        sql = (
            "SELECT c.chain_id,c.root_session,c.root_turn,c.reserved,c.used,c.revision,"
            "c.budget_epoch,c.epoch_used_base,c.last_reset,"
            "coalesce(a.pending,0),coalesce(a.paused,0) FROM messaging_chains c LEFT JOIN ("
            "SELECT chain_id,count(*) AS pending,sum(state='budget_paused') AS paused "
            f"FROM messaging_tasks_v2 WHERE chain_id IS NOT NULL AND {_ACTIVE} "
            "GROUP BY chain_id) a ON a.chain_id=c.chain_id"
        )
        args = _FINAL_STATES
        if ids is not None:
            sql += " WHERE c.chain_id IN (" + ",".join("?" for _ in ids) + ")"
            args += tuple(ids)
        return {
            row[0]: cls._chain_view(row[0], row[1:9], row[9], row[10])
            for row in db.execute(sql + " ORDER BY c.chain_id", args)
        }

    @staticmethod
    def _chain_view(
        cid: str, row: tuple[str, str, int, int, int, int, int, str | None],
        pending: int, paused: int,
    ) -> dict[str, object]:
        root_session, root_turn, reserved, used, revision, epoch, base, last_reset = row
        return {
            "chain_id": cid,
            "root_session": root_session,
            "root_turn": root_turn,
            "state": "waiting" if pending else "complete",
            "budget_mode": "unlimited",
            "limit": None,
            "remaining": None,
            "available_to_reserve": None,
            "reserved": reserved,
            "used": used,
            "used_total": used,
            "pending": pending,
            "paused_intents": paused,
            "revision": revision,
            "budget_epoch": epoch,
            "epoch_used_base": base,
            "used_in_epoch": used - base,
            "last_reset": human_budget.reset_view(last_reset),
        }

    async def chains(self) -> tuple[dict[str, object], ...]:
        return await self.state._run(lambda: tuple(self._chains(self.state._db()).values()))

    def _release_old_quota_pauses(self, db: sqlite3.Connection) -> int:
        """Re-admit intact, never-issued v15 quota pauses, retaining their FIFO sequence."""
        count = 0
        last_sequence = 0
        while True:
            rows = db.execute(
                "SELECT t.sequence,t.request_id,t.revision,t.chain_id,t.payload,c.budget_epoch "
                "FROM messaging_tasks_v2 t JOIN messaging_chains c ON c.chain_id=t.chain_id "
                "WHERE t.sequence>? AND t.state='budget_paused' AND t.permit_id IS NULL "
                "AND json_extract(t.payload,'$.reason')='chain_budget_exhausted' "
                "AND json_extract(t.payload,'$.sender.session_id')=t.sender_id "
                "AND json_extract(t.payload,'$.receiver.session_id')=t.receiver_id "
                "AND json_extract(t.payload,'$.request_key')=t.request_key "
                "AND NOT EXISTS (SELECT 1 FROM messaging_budget_events_v2 e "
                "WHERE e.chain_id=t.chain_id AND e.request_id=t.request_id "
                "AND (e.kind='consume' OR e.epoch=c.budget_epoch)) "
                "ORDER BY t.sequence LIMIT 256",
                (last_sequence,),
            ).fetchall()
            if not rows:
                return count
            for sequence, request_id, revision, chain_id, raw, epoch in rows:
                last_sequence = sequence
                task = task_value(raw)
                if (task.sequence, task.request_id, task.revision, task.chain_id) != (
                    sequence, request_id, revision, chain_id
                ):
                    continue
                if (
                    task.state != "budget_paused" or task.reason != "chain_budget_exhausted"
                    or task.budget_reserved or task.permit_id is not None
                    or task.permit_at is not None or task.actual_mode is not None
                    or task.native_input is not None or task.native_round is not None
                    or task.receiver_result is not None or task.reply_group_id is not None
                    or task.source_evidence or task.origin_candidates
                    or task.execution_owner is not None
                ):
                    # Only intact, never-issued requests can resume on upgrade.
                    continue
                waiting = replace(
                    task, budget_epoch=epoch, budget_reserved=True, state="queued", reason=None
                )
                self._budget(db, waiting, "reserve", 1)
                self._put(db, waiting)
                count += 1

    async def human_cursors(self) -> tuple[tuple[RouteSession, HumanCursor], ...]:
        return await self.state._run(lambda: human_budget.cursor_rows(self.state._db()))

    async def uninitialized_members(self) -> tuple[RouteSession, ...]:
        return await self.state._run(
            lambda: tuple(
                human_budget.SESSION.validate_json(r[0], strict=True)
                for r in self.state._db().execute(
                    "SELECT DISTINCT session_json FROM messaging_chain_members "
                    "WHERE joined_offset<0"
                )
            )
        )

    async def initialize_human_cursor(self, session: RouteSession, cursor: HumanCursor) -> None:
        def operation() -> None:
            with transaction(self.state._db()) as db:
                db.execute(
                    "INSERT OR IGNORE INTO messaging_human_cursors VALUES(?,?,?,?,NULL)",
                    (
                        session.session_id,
                        session.generation,
                        json.dumps(asdict(session)),
                        json.dumps(asdict(cursor)),
                    ),
                )
                db.execute(
                    "UPDATE messaging_chain_members SET joined_offset=? "
                    "WHERE session_id=? AND generation=? AND joined_offset<0",
                    (cursor.offset, session.session_id, session.generation),
                )

        await self.state._run(operation)

    async def apply_human_events(
        self,
        session: RouteSession,
        before: HumanCursor,
        after: HumanCursor,
        events: tuple[HumanEvent, ...],
    ) -> None:
        def operation() -> None:
            with transaction(self.state._db()) as db:
                human_budget.commit_events(db, session, before, after, events)

        await self.state._run(operation)

    async def human_error(self, session: RouteSession, code: str) -> None:
        await self.state._run(
            lambda: self.state._db().execute(
                "UPDATE messaging_human_cursors SET error=? WHERE session_id=? AND generation=?",
                (code, session.session_id, session.generation),
            )
        )

    async def resume_human_source(
        self,
        previous: RouteSession,
        current: RouteSession,
        before: HumanCursor,
        after: HumanCursor,
    ) -> None:
        def operation() -> None:
            with transaction(self.state._db()) as db:
                human_budget.resume_source(db, previous, current, before, after)

        await self.state._run(operation)

    async def repair_human_source(
        self, previous: RouteSession, current: RouteSession,
        before: HumanCursor, after: HumanCursor,
        members: tuple[tuple[str, int, str], ...],
        mode: Literal["metadata", "checkpoint"],
    ) -> None:
        """Explicit maintenance only; not exposed through messaging tools or normal polling."""
        def operation() -> None:
            with transaction(self.state._db()) as db:
                human_budget.repair_source(db, previous, current, before, after, members, mode)
        await self.state._run(operation)

    async def human_issues(self) -> list[dict[str, object]]:
        return await self.state._run(lambda: human_budget.scan_issues(self.state._db()))

    async def publish(self, group: ReplyGroup, notices: tuple[ReplyNotice, ...]) -> ReplyGroup:
        if hashlib.sha256(group.text.encode("utf-8")).hexdigest() != group.sha256:
            raise RouteError("reply_evidence_conflict")

        def operation() -> ReplyGroup:
            with transaction(self.state._db()) as db:
                old = db.execute(
                    "SELECT payload FROM messaging_reply_groups WHERE reply_group_id=?",
                    (group.reply_group_id,),
                ).fetchone()
                if old:
                    previous = GROUP.validate_json(old[0], strict=True, extra="forbid")
                    if (previous.sha256, previous.final_item_id) != (
                        group.sha256,
                        group.final_item_id,
                    ):
                        raise RouteError("reply_evidence_conflict")
                    group_value = replace(
                        previous,
                        members=tuple(sorted(set(previous.members + group.members))),
                        native_input_count=max(
                            previous.native_input_count, group.native_input_count
                        ),
                    )
                else:
                    group_value = group
                db.execute(
                    "INSERT INTO messaging_reply_groups VALUES(?,?,?,?,?) ON CONFLICT "
                    "(reply_group_id) DO UPDATE SET payload=excluded.payload",
                    (
                        group.reply_group_id,
                        group.receiver_session_id,
                        group.native_round,
                        group.sha256,
                        encode(group_value),
                    ),
                )
                for rid in group.members:
                    task = self._get(db, rid)
                    if task.state == "abandoned":
                        continue
                    if (
                        task.permit_id is None
                        or task.receiver.session_id != group.receiver_session_id
                        or task.receiver.generation != group.receiver_generation
                    ):
                        raise RouteError("reply_evidence_conflict")
                    old_member = db.execute(
                        "SELECT reply_group_id FROM messaging_reply_members WHERE request_id=?",
                        (rid,),
                    ).fetchone()
                    if old_member and old_member[0] != group.reply_group_id:
                        raise RouteError("reply_evidence_conflict")
                    db.execute(
                        "INSERT OR IGNORE INTO messaging_reply_members VALUES(?,?)",
                        (rid, group.reply_group_id),
                    )
                    if task.reply_group_id != group.reply_group_id:
                        self._put(
                            db,
                            replace(
                                task,
                                state="reply_received",
                                reason=task.reason
                                if task.reason == "native_mode_changed"
                                else None,
                                reply_group_id=group.reply_group_id,
                                native_round=group.native_round,
                            ),
                        )
                for notice in notices:
                    db.execute(
                        "INSERT OR IGNORE INTO messaging_notifications VALUES(?,?,?,?,?,?,?)",
                        (
                            notice.notification_id,
                            notice.reply_group_id,
                            notice.recipient.session_id,
                            notice.revision,
                            notice.state,
                            notice.permit_id,
                            encode(notice),
                        ),
                    )
                return group_value

        return await self.state._run(operation)

    async def reply(self, reply_group_id: str) -> ReplyGroup:
        def operation() -> ReplyGroup:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM messaging_reply_groups WHERE reply_group_id=?",
                    (reply_group_id,),
                )
                .fetchone()
            )
            if row is None:
                raise RouteError("not_found")
            return GROUP.validate_json(row[0], strict=True, extra="forbid")

        return await self.state._run(operation)

    async def reply_read_states(self, session_id: str) -> dict[str, tuple[bool, bool, bool]]:
        """Return tracked/partial/complete for this sender's non-abandoned reply groups."""
        def operation() -> dict[str, tuple[bool, bool, bool]]:
            rows = self.state._db().execute(
                "SELECT g.reply_group_id, g.rowid>b.group_rowid OR r.reply_group_id IS NOT NULL, "
                "r.partial_at IS NOT NULL, r.completed_at IS NOT NULL "
                "FROM messaging_reply_groups g CROSS JOIN messaging_reply_read_baseline b "
                "LEFT JOIN messaging_reply_reads r "
                "ON r.reply_group_id=g.reply_group_id AND r.session_id=? "
                "WHERE b.id=1 AND EXISTS (SELECT 1 FROM messaging_reply_members m "
                "JOIN messaging_tasks_v2 t ON t.request_id=m.request_id "
                "WHERE m.reply_group_id=g.reply_group_id AND t.sender_id=? "
                "AND t.state<>'abandoned')",
                (session_id, session_id),
            )
            return {row[0]: (bool(row[1]), bool(row[2]), bool(row[3])) for row in rows}

        return await self.state._run(operation)

    async def record_reply_read(
        self, reply_group_id: str, session_id: str, completed: bool, now: float,
    ) -> None:
        def operation() -> None:
            # A receiver may inspect a receipt too; that must not mark a sender's copy read.
            with transaction(self.state._db()) as db:
                owned = db.execute(
                    "SELECT 1 FROM messaging_reply_members m JOIN messaging_tasks_v2 t "
                    "ON t.request_id=m.request_id WHERE m.reply_group_id=? AND t.sender_id=? "
                    "AND t.state<>'abandoned' LIMIT 1", (reply_group_id, session_id),
                ).fetchone()
                if owned is None:
                    return
                db.execute(
                    "INSERT INTO messaging_reply_reads VALUES(?,?,?,?) "
                    "ON CONFLICT(reply_group_id,session_id) DO UPDATE SET "
                    "completed_at=COALESCE(messaging_reply_reads.completed_at,excluded.completed_at)",
                    (reply_group_id, session_id, now, now if completed else None),
                )

        await self.state._run(operation)

    async def notices(
        self, *, active: bool = False, recipient: str | None = None
    ) -> tuple[ReplyNotice, ...]:
        sql = "SELECT payload FROM messaging_notifications WHERE 1"
        if active:
            sql += " AND state IN ('pending','blocked','issued')"
        args: tuple[str, ...] = ()
        if recipient is not None:
            sql += " AND recipient_id=?"
            args = (recipient,)
        return await self.state._run(
            lambda: tuple(
                NOTICE.validate_json(row[0], strict=True, extra="forbid")
                for row in self.state._db().execute(sql + " ORDER BY rowid", args)
            )
        )

    @staticmethod
    def _notice_put(db: sqlite3.Connection, notice: ReplyNotice) -> ReplyNotice:
        value = replace(notice, revision=notice.revision + 1)
        changed = db.execute(
            "UPDATE messaging_notifications SET revision=?,state=?,permit_id=?,"
            "payload=? WHERE notification_id=? AND revision=?",
            (
                value.revision,
                value.state,
                value.permit_id,
                encode(value),
                value.notification_id,
                notice.revision,
            ),
        )
        if changed.rowcount != 1:
            raise RouteError("revision_conflict")
        return value

    async def notice_update(self, notice: ReplyNotice) -> ReplyNotice:
        return await self.state._run(lambda: self._notice_put(self.state._db(), notice))

    async def notice_permit(
        self, notice: ReplyNotice, permit_id: str, anchor: dict[str, object],
        *, deadline: float | None = None, execution_owner: str | None = None,
        now: float | None = None,
    ) -> ReplyNotice:
        def operation() -> ReplyNotice:
            with transaction(self.state._db()) as db:
                row = db.execute(
                    "SELECT payload FROM messaging_notifications WHERE notification_id=?",
                    (notice.notification_id,),
                ).fetchone()
                if row is None:
                    raise RouteError("not_found")
                old = NOTICE.validate_json(row[0], strict=True, extra="forbid")
                if old.revision != notice.revision or old.permit_id is not None:
                    raise RouteError("permit_unavailable")
                if deadline is not None and time.monotonic() >= deadline:
                    raise RouteError("receiver_claim_expired")
                return self._notice_put(
                    db,
                    replace(
                        old, state="issued", permit_id=permit_id, anchor=anchor, reason=None,
                        execution_owner=execution_owner, permit_at=now,
                    ),
                )

        return await self.state._run(operation)

    async def record_receiver_result(
        self, receiver: RouteSession, owner: str, item_id: str, permit_id: str,
        state: str, reason: str | None, *, notification: bool = False,
    ) -> None:
        if state not in ("not_sent", "write_unconfirmed", "unknown"):
            raise RouteError("invalid_input")
        report = state, reason

        def operation() -> None:
            with transaction(self.state._db()) as db:
                if notification:
                    row = db.execute(
                        "SELECT payload FROM messaging_notifications WHERE notification_id=?",
                        (item_id,),
                    ).fetchone()
                    if row is None:
                        raise RouteError("not_found")
                    value: RouteTask | ReplyNotice = NOTICE.validate_json(
                        row[0], strict=True, extra="forbid"
                    )
                else:
                    value = self._get(db, item_id)
                target = value.recipient if isinstance(value, ReplyNotice) else value.receiver
                if (
                    (target.session_id, target.generation)
                    != (receiver.session_id, receiver.generation)
                    or value.execution_owner != owner
                    or value.permit_id != permit_id
                ):
                    raise RouteError("permit_unavailable")
                if value.receiver_result is not None:
                    if value.receiver_result != report:
                        raise RouteError("receiver_result_conflict")
                    return  # An acknowledgement can be lost; identical reporting is idempotent.
                if isinstance(value, ReplyNotice):
                    updated_notice = replace(value, receiver_result=report)
                    if value.state in ("issued", "unknown"):
                        updated_notice = replace(
                            updated_notice,
                            state="issued" if state == "write_unconfirmed" else state,
                            reason=reason,
                        )
                    self._notice_put(db, updated_notice)
                else:
                    updated_task = replace(value, receiver_result=report)
                    if value.state in ("delivering", "unknown") and value.reply_group_id is None:
                        # Native proof takes precedence over a late contradictory executor result.
                        if value.native_input is None:
                            updated_task = replace(
                                updated_task,
                                state="awaiting_reply" if state == "write_unconfirmed" else state,
                                reason=reason,
                            )
                    self._put(db, updated_task)

        await self.state._run(operation)

    async def wake_view(self, session: RouteSession) -> dict[str, object]:
        def operation() -> dict[str, object]:
            row = (
                self.state._db()
                .execute(
                    "SELECT started_at,state FROM messaging_wake_attempts "
                    "WHERE session_id=? AND native_generation=?",
                    (session.session_id, session.generation),
                )
                .fetchone()
            )
            return (
                {"state": row[1], "started_at": row[0]}
                if row
                else {"state": "idle", "started_at": None}
            )

        return await self.state._run(operation)

    async def reserve_wake(self, session: RouteSession, now: float) -> tuple[bool, float, str]:
        def operation() -> tuple[bool, float, str]:
            with transaction(self.state._db()) as db:
                row = db.execute(
                    "SELECT native_generation,started_at,state FROM "
                    "messaging_wake_attempts WHERE session_id=?",
                    (session.session_id,),
                ).fetchone()
                if row is not None and row[0] == session.generation and row[2] != "available":
                    return False, float(row[1]), str(row[2])
                db.execute(
                    "INSERT INTO messaging_wake_attempts VALUES(?,?,?,?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "native_generation=excluded.native_generation,"
                    "started_at=excluded.started_at,state=excluded.state",
                    (session.session_id, session.generation, now, "waking"),
                )
                return True, now, "waking"

        return await self.state._run(operation)

    async def wake_state(self, session: RouteSession, state: str) -> None:
        await self.state._run(
            lambda: self.state._db().execute(
                "UPDATE messaging_wake_attempts SET state=? "
                "WHERE session_id=? AND native_generation=?",
                (state, session.session_id, session.generation),
            )
        )

    async def recover(self) -> int:
        def operation() -> int:
            with transaction(self.state._db()) as db:
                for row in list(
                    db.execute("SELECT payload FROM messaging_tasks_v2 WHERE state='delivering'")
                ):
                    task = task_value(row[0])
                    self._put(db, replace(task, state="unknown", reason="restart_after_permit"))
                for row in list(
                    db.execute("SELECT payload FROM messaging_notifications WHERE state='issued'")
                ):
                    notice = NOTICE.validate_json(row[0], strict=True, extra="forbid")
                    self._notice_put(
                        db, replace(notice, state="unknown", reason="restart_after_notice_permit")
                    )
                db.execute("DELETE FROM messaging_receiver_runtime")
                return self._release_old_quota_pauses(db)

        return await self.state._run(operation)
