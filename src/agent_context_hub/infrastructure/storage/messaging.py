"""Durable idempotency, receiver slots and user-turn budgets in one SQLite transaction."""

import json
from collections.abc import Callable
from dataclasses import asdict, replace

from pydantic import TypeAdapter

from agent_context_hub.application.message_task_ports import TaskCodec
from agent_context_hub.domain.errors import ErrorCode as E
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_tasks import (
    WRITE_PERMIT_SECONDS,
    MessageSource,
    MessageTask,
    WorkerResult,
    WriteTicket,
)
from agent_context_hub.domain.messaging import (
    CodexCaller,
    MessageState,
    ReplyObservation,
    authorize_binding,
    check_round_budget,
)
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot
from agent_context_hub.domain.models import ObjectRef

from .messaging_peers import BINDING, MEMBER
from .sqlite import SqliteState
from .sync_codec import decode

TASK = TypeAdapter(MessageTask)
S = MessageState


class SqliteMessages:
    def __init__(self, state: SqliteState, codec: TaskCodec) -> None:
        self.state, self.codec = state, codec

    async def _transaction[T](self, operation: Callable[[], T]) -> T:
        return await self.state._run(
            lambda: self.state._transaction(self.state._view().generation, operation)
        )

    def _get(self, request_id: str) -> MessageTask:
        row = (
            self.state._db()
            .execute("SELECT payload FROM messaging_tasks WHERE request_id=?", (request_id,))
            .fetchone()
        )
        if row is None:
            raise HubError(E.NOT_FOUND)
        return decode(TASK, row[0])

    async def get(self, request_id: str) -> MessageTask:
        return await self.state._run(lambda: self._get(request_id))

    def _find(self, caller: CodexCaller, key: str, fingerprint: str) -> MessageTask | None:
        row = (
            self.state._db()
            .execute(
                "SELECT payload FROM messaging_tasks WHERE sender_id=? AND request_key=?",
                (caller.thread_id, key),
            )
            .fetchone()
        )
        if row is None:
            return None
        task = decode(TASK, row[0])
        if task.input_sha256 != fingerprint:
            raise HubError(E.REQUEST_KEY_CONFLICT)
        return task

    async def find(
        self, caller: CodexCaller, request_key: str, fingerprint: str
    ) -> MessageTask | None:
        return await self.state._run(lambda: self._find(caller, request_key, fingerprint))

    def _check_binding(self, task: MessageTask) -> None:
        authorize_binding(
            task.binding, task.receipt.caller, task.sender.project_id, task.receiver.identity
        )
        db = self.state._db()
        row = db.execute(
            "SELECT payload FROM messaging_bindings WHERE binding_id=?", (task.binding.binding_id,)
        ).fetchone()
        if row is None or decode(BINDING, row[0]) != task.binding or not task.binding.enabled:
            raise HubError(E.CALLER_NOT_BOUND)
        for peer in (task.sender, task.receiver.peer):
            row = db.execute(
                "SELECT payload FROM messaging_members WHERE actor_key=?", (peer.key,)
            ).fetchone()
            if row is None:
                raise HubError(E.CALLER_NOT_BOUND)
            member = decode(MEMBER, row[0])
            if not member.enabled or not member.peer.same_identity(peer):
                raise HubError(E.CALLER_NOT_BOUND)
            if peer.endpoint == "claude" and member.versions != task.receiver.runtime.versions:
                raise HubError(E.RUNTIME_IDENTITY_CHANGED)

    def _write(self, task: MessageTask, *, insert: bool = False) -> MessageTask:
        r = task.receipt
        payload = json.dumps(asdict(task), ensure_ascii=False, allow_nan=False)
        if insert:
            self.state._db().execute(
                "INSERT INTO messaging_tasks VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    r.request_id,
                    r.caller.thread_id,
                    r.request_key,
                    r.receiver.desktop_id,
                    r.binding_id,
                    task.revision,
                    int(r.state.holds_receiver_slot),
                    r.state.value,
                    payload,
                ),
            )
        else:
            self.state._db().execute(
                "UPDATE messaging_tasks SET revision=?,holds_slot=?,state=?,payload=? "
                "WHERE request_id=?",
                (
                    task.revision,
                    int(r.state.holds_receiver_slot),
                    r.state.value,
                    payload,
                    r.request_id,
                ),
            )
        return task

    def _move(self, task: MessageTask, state: MessageState, reason: str) -> MessageTask:
        return self._write(
            replace(
                task,
                receipt=replace(task.receipt, state=state),
                revision=task.revision + 1,
                reason=reason,
            )
        )

    async def create(self, task: MessageTask) -> MessageTask:
        def write() -> MessageTask:
            old = self._find(task.receipt.caller, task.receipt.request_key, task.input_sha256)
            if old:
                return old
            self._check_binding(task)
            key = task.receipt.round_key
            used = (
                self.state._db()
                .execute(
                    "SELECT claimed FROM messaging_rounds "
                    "WHERE sender_id=? AND receiver_id=? AND turn_id=?",
                    (key.codex_thread_id, key.claude_desktop_id, key.user_turn_id),
                )
                .fetchone()
            )
            check_round_budget(used[0] if used else 0)
            busy = (
                self.state._db()
                .execute(
                    "SELECT 1 FROM messaging_tasks WHERE receiver_id=? AND holds_slot=1",
                    (task.receipt.receiver_slot_key,),
                )
                .fetchone()
            )
            if busy:
                raise HubError(E.TARGET_BUSY)
            return self._write(task, insert=True)

        return await self._transaction(write)

    async def queued(self, binding_id: str) -> MessageTask | None:
        def read() -> MessageTask | None:
            row = (
                self.state._db()
                .execute(
                    "SELECT payload FROM messaging_tasks "
                    "WHERE binding_id=? AND state='created' LIMIT 1",
                    (binding_id,),
                )
                .fetchone()
            )
            return decode(TASK, row[0]) if row else None

        return await self.state._run(read)

    async def claim(
        self,
        request_id: str,
        claim_id: str,
        instance: str,
        source: MessageSource,
        receiver: ReceiverSnapshot,
        now: float,
    ) -> MessageTask | None:
        def write() -> MessageTask | None:
            task = self._get(request_id)
            if task.receipt.state != S.CREATED:
                return None  # Never return another execution grant, even after response loss.
            self._check_binding(task)
            if task.receiver.runtime != receiver.runtime or not task.receiver.peer.same_identity(
                receiver.peer
            ):
                raise HubError(E.RUNTIME_IDENTITY_CHANGED)
            key = task.receipt.round_key
            db = self.state._db()
            row = db.execute(
                "SELECT claimed FROM messaging_rounds "
                "WHERE sender_id=? AND receiver_id=? AND turn_id=?",
                (key.codex_thread_id, key.claude_desktop_id, key.user_turn_id),
            ).fetchone()
            count = row[0] if row else 0
            check_round_budget(count)
            frozen = self.codec.freeze(task, count + 1)
            db.execute(
                "INSERT INTO messaging_rounds VALUES(?,?,?,?) "
                "ON CONFLICT(sender_id,receiver_id,turn_id) DO UPDATE SET claimed=excluded.claimed",
                (key.codex_thread_id, key.claude_desktop_id, key.user_turn_id, count + 1),
            )
            return self._write(
                replace(
                    task,
                    receipt=replace(task.receipt, state=S.CLAIMED, body_sha256=frozen.body_sha256),
                    revision=task.revision + 1,
                    claim_id=claim_id,
                    claim_instance=instance,
                    claimed_at=now,
                    round_number=count + 1,
                    source=source,
                    frozen=frozen,
                    reason="claimed_once",
                )
            )

        return await self._transaction(write)

    async def permit(
        self, task: MessageTask, permit_id: str, now: float, deadline: float | None = None
    ) -> WriteTicket | None:
        def write() -> WriteTicket | None:
            current = self._get(task.receipt.request_id)
            if (
                current.receipt.state != S.CLAIMED
                or current.claim_id != task.claim_id
                or current.permit_id is not None
            ):
                return None
            self._check_binding(current)
            if current.claimed_at is None or not 0 <= now - current.claimed_at <= 10:
                return None
            assert current.source is not None and current.frozen is not None
            assert current.claim_id is not None and current.claim_instance is not None
            expires = now + WRITE_PERMIT_SECONDS
            if deadline is not None:
                expires = min(expires, deadline)
            if expires <= now:
                return None
            self._move(
                replace(current, permit_id=permit_id, permit_expires_at=expires),
                S.CLAIMED,
                "write_permitted_once",
            )
            return WriteTicket(
                current.receipt.request_id,
                current.claim_id,
                permit_id,
                current.claim_instance,
                current.receiver,
                current.source,
                current.frozen,
                expires,
            )

        return await self._transaction(write)

    async def unsent(self, task: MessageTask, reason: str, *, busy: bool = False) -> MessageTask:
        def write() -> MessageTask:
            current = self._get(task.receipt.request_id)
            if current.receipt.state != S.CREATED:
                return current
            return self._move(current, S.BUSY_NOT_SENT if busy else S.NOT_SENT_CONFIRMED, reason)

        return await self._transaction(write)

    async def report(self, request_id: str, claim_id: str, result: WorkerResult) -> MessageTask:
        def write() -> MessageTask:
            task = self._get(request_id)
            if task.claim_id != claim_id:
                raise HubError(E.AUTHENTICATION)
            if not task.receipt.state.holds_receiver_slot:
                return task
            if (
                result.reason in ("binding_changed", "busy_before_write")
                and task.permit_id is not None
            ):
                return task  # A racing failed permit check cannot retract an emitted permit.
            if task.observation and task.observation.root_evidence:
                # Native receipt evidence outranks a late transport report.
                return task
            state = {
                "not_sent": S.NOT_SENT_CONFIRMED,
                "write_unconfirmed": S.WRITE_UNCONFIRMED,
                "unknown_after_claim": S.UNKNOWN_AFTER_CLAIM,
            }[result.state]
            if result.state == "write_unconfirmed" and task.permit_id is None:
                raise HubError(E.INVALID_INPUT)
            return self._move(task, state, result.reason)

        return await self._transaction(write)

    async def observed(
        self, task: MessageTask, value: ReplyObservation, evidence: ObjectRef | None
    ) -> MessageTask:
        def write() -> MessageTask:
            current = self._get(task.receipt.request_id)
            if not current.receipt.state.holds_receiver_slot:
                return current
            if current.claim_id != task.claim_id or value.request_id != current.receipt.request_id:
                raise HubError(E.INVALID_INPUT)
            if value.reply is not None and (evidence is None or not value.capability_verified):
                raise HubError(E.INSUFFICIENT_EVIDENCE)
            if current.observation == value:
                return current
            state, reason = value.state, value.reason
            if (
                value.state == S.WRITE_UNCONFIRMED
                and value.root_evidence is None
                and current.receipt.state in (S.CLAIMED, S.UNKNOWN_AFTER_CLAIM)
            ):
                # Absence of a peer root does not prove that a message frame was written.
                state, reason = current.receipt.state, current.reason
            return self._move(
                replace(current, observation=value, evidence_object=evidence),
                state,
                reason,
            )

        return await self._transaction(write)

    async def abandon(self, request_id: str, revision: int) -> MessageTask:
        def write() -> MessageTask:
            task = self._get(request_id)
            if task.revision != revision or not task.receipt.state.holds_receiver_slot:
                raise HubError(E.STALE_DECISION)
            return self._move(task, S.ABANDONED_BY_USER, "panel_abandoned_not_recalled")

        return await self._transaction(write)

    async def pending(self) -> tuple[MessageTask, ...]:
        return await self.state._run(
            lambda: tuple(
                decode(TASK, r[0])
                for r in self.state._db().execute(
                    "SELECT payload FROM messaging_tasks WHERE holds_slot=1 ORDER BY rowid"
                )
            )
        )

    async def recover(self) -> None:
        def write() -> None:
            rows = list(
                self.state._db().execute("SELECT payload FROM messaging_tasks WHERE holds_slot=1")
            )
            for row in rows:
                task = decode(TASK, row[0])
                if task.receipt.state == S.CREATED:
                    self._move(task, S.NOT_SENT_CONFIRMED, "service_restarted_before_claim")
                elif task.receipt.state == S.CLAIMED:
                    self._move(task, S.UNKNOWN_AFTER_CLAIM, "service_restarted_after_claim")

        await self._transaction(write)
