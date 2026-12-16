"""Bidirectional peer-message orchestration, independent of any active Codex relay turn."""

import asyncio
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from typing import cast

from agent_context_hub.domain.endpoints import MESSAGE_ENDPOINTS
from agent_context_hub.domain.message_routes import (
    RECEIVER_CLAIM_SECONDS,
    ROUND_CLOSURE_POLICY,
    CallerOrigin,
    ChainOrigin,
    ReplyGroup,
    ReplyNotice,
    RouteError,
    RouteInput,
    RouteSession,
    RouteTask,
    WakeCaller,
)

from .claude_wake import CONFIRM_SECONDS, EXIT_SECONDS, HOLD_SECONDS, WakeWaiters
from .core_ports import Clock, Identifiers
from .message_route_ports import (
    TERMINAL,
    HumanMaintenance,
    RouteCodec,
    RouteDirectory,
    RouteGuard,
    RouteLedger,
    RouteTransport,
    TaskPageSelector,
)

OBSERVABLE = frozenset({"delivering", "delivered", "awaiting_reply", "unknown"})


@asynccontextmanager
async def claim_lock(lock: asyncio.Lock, deadline: float) -> AsyncIterator[bool]:
    acquired = False
    try:
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                await lock.acquire()
                acquired = True
        except TimeoutError:
            pass
        yield acquired
    finally:
        if acquired:
            lock.release()


def never_permitted(task: RouteTask) -> bool:
    """An unresolved admission without a chain, reservation or write permit."""
    return (
        task.state == "blocked"
        and task.reason == "origin_chain_ambiguous"
        and task.chain_id is None
        and not task.budget_reserved
        and task.permit_id is None
    )


def predecessor(tasks: tuple[RouteTask, ...], task: RouteTask) -> RouteTask | None:
    earlier = [
        t
        for t in tasks
        if t.sequence < task.sequence
        and t.receiver.session_id == task.receiver.session_id
        and t.state not in TERMINAL
        and not never_permitted(t)
    ]
    # Unknown inserts also block later writes. A queue must wait for an earlier
    # issued insert's whole native round, even when no Hub queue task owns that round.
    return next((t for t in earlier if t.state == "unknown"), None) or next(
        (
            t
            for t in earlier
            if task.mode == "queue" and (t.mode == "queue" or t.permit_id is not None)
        ),
        None,
    )


class SessionMessaging:
    def __init__(
        self,
        directory: RouteDirectory,
        ledger: RouteLedger,
        codec: RouteCodec,
        transport: RouteTransport,
        clock: Clock,
        ids: Identifiers,
        *,
        poll_seconds: float = 2,
        human_observer: HumanMaintenance | None = None,
        guard: RouteGuard | None = None,
        read_scope: Callable[[], AbstractContextManager[None]] = nullcontext,
        wake_hooks: bool = False,
        wake_available: Callable[[], bool] | None = None,
    ) -> None:
        self.directory, self.ledger, self.codec = directory, ledger, codec
        self.transport, self.clock, self.ids = transport, clock, ids
        self.poll_seconds = poll_seconds
        self._scan: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._waiters: set[str] = set()
        self.last_error: str | None = None
        self.human_observer, self.guard = human_observer, guard
        self._read_scope = read_scope
        self._human_scan: asyncio.Task[None] | None = None
        self._human_scan_failed = False
        self.wake_hooks = WakeWaiters() if wake_hooks else None
        self._wake_available = wake_available or (lambda: True)

    async def _allowed(
        self,
        sender: RouteSession | None,
        receiver: RouteSession,
        action: str,
        anchor: dict[str, object] | None = None,
    ) -> bool:
        allow = getattr(self.guard, "allow", None)
        if allow is None:
            return self.guard is None or await self.guard.check()
        source = (anchor or {}).get("_ach_source_runtime")
        admission = (anchor or {}).get("_ach_source_admission")
        return bool(
            await allow(
                sender,
                receiver,
                action,
                source_runtime=source if isinstance(source, dict) else None,
                source_admission=admission if isinstance(admission, dict) else None,
                legacy_admitted=anchor is not None and "_ach_source_runtime" not in anchor,
            )
        )

    async def _permit_ready(self) -> bool:
        if self.guard is None:
            return True
        check = getattr(self.guard, "before_permit", self.guard.check)
        return bool(await check())

    async def _bind(
        self,
        item: RouteTask | ReplyNotice,
        permit_id: str,
        at: float,
        anchor: dict[str, object],
    ) -> dict[str, object]:
        if isinstance(item, RouteTask):
            anchor = {**item.anchor, **anchor}
        bind = getattr(self.transport, "bind_permit", None)
        return cast(dict[str, object], await bind(item, permit_id, at, anchor)) if bind else anchor

    async def current(self, session: RouteSession) -> RouteSession:
        now = await self.directory.identify(session.session_id)
        if (now.generation, now.project_key) != (session.generation, session.project_key):
            raise RouteError("runtime_generation_changed")
        return now

    async def dispatch(self, caller: CallerOrigin, value: RouteInput) -> dict[str, object]:
        """Return the immediate receipt to callers that do not use wait()."""
        return await self.task_view(await self.admit(caller, value))

    async def admit(self, caller: CallerOrigin, value: RouteInput) -> RouteTask:
        """Resolve the key and admit once, without expanding a receipt."""
        await self.current(caller.session)
        fingerprint = self.codec.fingerprint(value)
        old = await self.ledger.find(caller.session.session_id, value.request_key, fingerprint)
        if old is not None:
            return old
        receiver = await self.directory.identify(value.target_session_id)
        if receiver.session_id == caller.session.session_id:
            raise RouteError("self_target")
        if (
            caller.kind == "peer"
            and MESSAGE_ENDPOINTS[caller.session.endpoint].transport == "sidecar"
        ):
            # The receiving model can forward before the next observation tick.
            # Catch up on these specific originals. The ledger still verifies each
            # permit, sender, item ID, execution and exact body digest.
            async with self._lock:
                for rid in set(caller.parent_ids):
                    src = await self.ledger.get(rid)
                    if src.receiver.session_id != caller.session.session_id:
                        raise RouteError("origin_chain_unverified")
                    if src.permit_id and not src.native_input:
                        await self._observe((src,))
        chain: ChainOrigin | None
        candidates: tuple[str, ...] = ()
        try:
            chain = await self.ledger.chain_origin(caller, self.codec.human_chain(caller))
        except RouteError as error:
            if error.code != "origin_chain_ambiguous":
                raise
            chain, candidates = None, error.candidates
        rid = str(self.ids.new())
        envelope = self.codec.envelope(rid, caller, value, chain or ChainOrigin("", "", ""))
        anchor: dict[str, object] = {}
        if caller.runtime_identity:
            attest = getattr(self.guard, "source_anchor", None)
            anchor = (
                await attest(caller.session, caller.runtime_identity)
                if attest
                else {"_ach_source_runtime": caller.runtime_identity}
            )
        binding = getattr(self.transport, "task_binding", None)
        if binding is not None:
            anchor.update(binding(caller.session, receiver))
        task = RouteTask(
            rid,
            value.request_key,
            fingerprint,
            caller.session,
            receiver,
            caller.turn_id,
            chain.chain_id if chain else None,
            chain.parents if chain else (),
            value.delivery_mode,
            envelope,
            self.clock.now(),
            origin_candidates=candidates,
            anchor={**anchor, ROUND_CLOSURE_POLICY: 1},
        )
        return await self.ledger.admit(task, chain)

    async def owned(self, caller: CallerOrigin, request_id: str) -> RouteTask:
        await self.current(caller.session)
        task = await self.ledger.get(request_id)
        if caller.session.session_id not in (task.sender.session_id, task.receiver.session_id):
            raise RouteError("receipt_not_owned")
        return task

    async def abandon(self, caller: CallerOrigin, request_id: str) -> dict[str, object]:
        # Identity is verified by the transport; no human-root or new-chain grant.
        await self.current(caller.session)
        async with self._lock:
            task = await self.ledger.abandon_sender(caller.session, request_id)
        return await self.task_view(task)

    async def task_view(self, task: RouteTask) -> dict[str, object]:
        page, _ = await self.task_views(task)
        return page[0]

    async def task_views(
        self, select: TaskPageSelector | RouteTask
    ) -> tuple[list[dict[str, object]], str | None]:
        snapshot = await self.ledger.task_view_snapshot(select)
        if not snapshot.page:
            return [], snapshot.next_cursor
        by_id = {}
        first_unknown: dict[str, RouteTask] = {}
        counts: Counter[str] = Counter()
        positions: dict[str, int] = {}
        for item in snapshot.related:
            sid = item.receiver.session_id
            by_id[item.request_id] = item
            if item.state == "unknown":
                first_unknown.setdefault(sid, item)
            if item.mode == "queue" and item.permit_id is None and item.state not in TERMINAL:
                counts[sid] += 1
                positions[item.request_id] = counts[sid]

        views = []
        for task in snapshot.page:
            view = task.public()
            view["queue_position"] = (
                positions.get(task.request_id) if task.mode == "queue" else None
            )
            earlier = first_unknown.get(task.receiver.session_id)
            barrier = earlier if earlier and earlier.sequence < task.sequence else None
            view["ordering_barrier"] = barrier.request_id if barrier else None
            view["ordering_barrier_reason"] = barrier.reason if barrier else None
            candidates = sorted(
                (by_id[rid] for rid in set(task.origin_candidates) if rid in by_id),
                key=lambda row: row.sequence,
            )
            view["origin_candidates"] = [
                {"request_id": t.request_id, "sender": t.sender.public(), "chain_id": t.chain_id}
                for t in candidates
            ]
            view.update(reply_state="pending" if task.permit_id else "none", shared_with=[])
            notification_id: str | None = None
            notice_state = "not_needed"
            view["reply_read_state"] = "not_available"
            view["reply_notice_mode"] = (
                "notify" if self.supports_notice(task.sender) else "read_only"
            )
            if task.reply_group_id is not None:
                group = snapshot.replies[task.reply_group_id]
                view.update(
                    reply_state="available_shared" if group.shared else "available_single",
                    shared_with=list(group.members), native_input_count=group.native_input_count,
                    other_native_input_count=max(0, group.native_input_count - len(group.members)),
                )
                owner = task.reply_group_id, task.sender.session_id
                view["reply_read_state"] = snapshot.reads.get(owner, "untracked")
                notice = snapshot.notices.get(owner)
                if notice is not None:
                    notification_id, notice_state = notice
            view.update(notification_id=notification_id, reply_notice_state=notice_state)
            view["budget"] = (
                snapshot.chains.get(task.chain_id) if task.chain_id is not None else None
            )
            views.append(view)
        return views, snapshot.next_cursor

    async def ready_replies(
        self,
        caller: CallerOrigin,
        exclude_group: str | None,
        *,
        display: bool,
    ) -> dict[str, object]:
        try:
            sid = caller.session.session_id
            states = await self.ledger.reply_read_states(sid)
            tasks: tuple[RouteTask, ...] | None = None
            groups = []
            untracked = 0
            for gid, (tracked, partial, complete) in states.items():
                if gid == exclude_group or complete:
                    continue
                if not tracked:
                    untracked += 1
                    continue
                if tasks is None:
                    tasks = await self.ledger.tasks()
                owned = tuple(
                    t
                    for t in tasks
                    if t.sender.session_id == sid
                    and t.reply_group_id == gid
                    and t.state != "abandoned"
                )
                if not owned:
                    continue
                group = await self.ledger.reply(gid)
                groups.append((group, owned, partial))
            groups.sort(key=lambda item: (item[0].created_at, item[0].reply_group_id))
            ready = []
            for group, owned, partial in groups[:10]:
                page = self.codec.reply_page(
                    group, owned[0].request_id, None, 16384, display=display
                )
                source = owned[0].receiver
                ready.append(
                    {
                        "request_ids": [t.request_id for t in owned],
                        "reply_group_id": group.reply_group_id,
                        "reply_from": {
                            "session_id": source.session_id,
                            "endpoint": source.endpoint,
                            "title": source.title,
                        },
                        "total_bytes": page["total_bytes"],
                        "whole_reply_shared": group.shared,
                        "partially_read": partial,
                    }
                )
            return {
                "ready_replies": ready,
                "ready_replies_total": len(groups),
                "untracked_before": untracked,
            }
        except Exception:
            # Reading progress is advisory. Never discard a valid reply if tracking fails,
            # and never present an unavailable list as an empty, fully-read inbox.
            return {"ready_replies_unavailable": True}

    async def _waiting_result(
        self,
        caller: CallerOrigin,
        task: RouteTask,
        reason: str,
        *,
        display: bool,
    ) -> dict[str, object]:
        return {
            "task": await self.task_view(task),
            "reply_page": None,
            "wait_reason": reason,
            **await self.ready_replies(caller, task.reply_group_id, display=display),
        }

    async def read_reply(
        self,
        caller: CallerOrigin,
        request_id: str,
        cursor: str | None = None,
        limit: int = 16384,
        *,
        display: bool = False,
    ) -> dict[str, object]:
        task = await self.owned(caller, request_id)
        if task.reply_group_id is None:
            raise RouteError("reply_pending")
        group = await self.ledger.reply(task.reply_group_id)
        result = self.codec.reply_page(group, request_id, cursor, limit, display=display)
        try:
            # Persist only after a valid page has been produced. This records tool access,
            # not human acknowledgement; notification delivery never marks a reply read.
            await self.ledger.record_reply_read(
                group.reply_group_id,
                caller.session.session_id,
                result["next_cursor"] is None,
                self.clock.now(),
            )
        except Exception:
            result["read_tracking_unavailable"] = True
        # An explicit read consumes the existing notification intent.
        for notice in await self.ledger.notices(
            active=True, recipient=caller.session.session_id
        ):
            if (
                notice.reply_group_id == group.reply_group_id
                and notice.recipient.session_id == caller.session.session_id
                and notice.permit_id is None
                and notice.state in ("pending", "blocked")
            ):
                with suppress(RouteError):
                    await self.ledger.notice_update(
                        replace(notice, state="suppressed", reason="reply_read_requested")
                    )
        result.update(await self.ready_replies(caller, group.reply_group_id, display=display))
        return result

    async def wait(
        self,
        caller: CallerOrigin,
        request_id: str,
        seconds: int = 40,
        *,
        display: bool = False,
    ) -> dict[str, object]:
        if type(seconds) is not int or not 0 <= seconds <= 40:
            raise RouteError("invalid_input")
        task = await self.owned(caller, request_id)
        deadline = asyncio.get_running_loop().time() + seconds
        self._waiters.add(request_id)
        try:
            while True:
                task = await self.owned(caller, request_id)
                if task.reply_group_id:
                    page = await self.read_reply(caller, request_id, display=display)
                    return {
                        "task": await self.task_view(task),
                        "reply_page": page,
                        "wait_reason": None,
                        **{
                            key: value
                            for key, value in page.items()
                            if key.startswith("ready_replies") or key == "untracked_before"
                        },
                    }
                incoming = await self.ledger.tasks(
                    active=True, receiver=caller.session.session_id
                )
                if any(
                    t.receiver.session_id == caller.session.session_id
                    and t.state == "blocked"
                    and t.reason == "receiver_busy_queued"
                    and t.permit_id is None
                    and predecessor(incoming, t) is None
                    for t in incoming
                ):
                    return await self._waiting_result(
                        caller, task, "inbound_waiting", display=display
                    )
                reason = task.reason
                if task.state in ("queued", "waking", "budget_paused", "blocked"):
                    # Waiting here can prevent the very round which releases the receiver.
                    return await self._waiting_result(
                        caller,
                        task,
                        reason or "queue_or_dependency_wait",
                        display=display,
                    )
                if task.state in TERMINAL or task.state == "unknown":
                    return await self._waiting_result(
                        caller, task, reason or task.state, display=display
                    )
                left = deadline - asyncio.get_running_loop().time()
                if left <= 0:
                    return await self._waiting_result(
                        caller,
                        task,
                        "wait_timeout_task_retained",
                        display=display,
                    )
                await asyncio.sleep(min(0.1, left))
        finally:
            self._waiters.discard(request_id)

    def supports_notice(self, session: RouteSession) -> bool:
        return MESSAGE_ENDPOINTS[session.endpoint].supports_notice(
            relay=getattr(self.transport, "relay", None) is not None
        )

    async def _publish(self, group: ReplyGroup) -> None:
        members = tuple([await self.ledger.get(rid) for rid in group.members])
        senders = {
            task.sender.session_id: task.sender for task in members if task.state != "abandoned"
        }
        notices = []
        for sid, recipient in senders.items():
            # Still publish the reply atomically, without an undeliverable notification.
            if not self.supports_notice(recipient):
                continue
            owned = tuple(
                task
                for task in members
                if task.sender.session_id == sid and task.state != "abandoned"
            )
            nid = str(self.ids.new())
            notices.append(
                ReplyNotice(
                    nid,
                    group.reply_group_id,
                    recipient,
                    tuple(task.request_id for task in owned),
                    tuple(sorted({task.chain_id for task in owned if task.chain_id is not None})),
                    self.codec.notification(nid, group, recipient, owned),
                )
            )
        await self.ledger.publish(group, tuple(notices))

    async def _observe(self, tasks: tuple[RouteTask, ...]) -> None:
        pending = {
            t.request_id: t for t in tasks if t.state in OBSERVABLE and t.permit_id is not None
        }
        if not pending:
            return
        results = await self.transport.observe(tuple(pending.values()))
        groups: dict[str, ReplyGroup] = {}
        for result in results:
            task = await self.ledger.get(result.request_id)
            if task.state in TERMINAL:
                continue
            before = pending.get(task.request_id)
            if before is None or task.permit_id != before.permit_id:
                continue
            if result.final is None and (
                before.revision != task.revision
                or (
                    result.state == "unknown" and result.reason == "receiver_result_missing"
                    and (task.state != "delivering" or task.receiver_result is not None)
                )
            ):
                continue
            if result.closes_interrupted_round and (
                not task.may_close_round(
                    result.native_round, result.native_input, result.actual_mode
                )
                or not task.has_window(result.evidence)
            ):
                continue
            # Evidence of activity is diagnostic only. It cannot grant a permit, close
            # a request or substitute for the immutable reply.
            activity = (
                result.assistant_activity
                and result.native_input is not None and result.native_round is not None
                and not task.has_activity(result.native_round, result.native_input)
            )
            if result.final is not None:
                groups[result.final.reply_group_id] = result.final
                await self.ledger.update(
                    replace(
                        task,
                        reason=result.reason,
                        native_round=result.native_round or result.final.native_round,
                        native_input=result.native_input,
                        actual_mode=result.actual_mode,
                        source_evidence=task.source_evidence + result.evidence,
                    )
                )
            elif activity or (
                task.state,
                task.reason,
                task.native_round,
                task.native_input,
                task.actual_mode,
            ) != (
                result.state,
                result.reason,
                result.native_round,
                result.native_input,
                result.actual_mode,
            ):
                evidence = task.source_evidence + result.evidence
                if activity:
                    evidence += ({
                        "kind": "assistant_activity",
                        "native_round": result.native_round,
                        "native_input": result.native_input,
                    },)
                await self.ledger.update(
                    replace(
                        task,
                        state=result.state,
                        reason=result.reason,
                        native_round=result.native_round,
                        native_input=result.native_input,
                        actual_mode=result.actual_mode,
                        source_evidence=evidence,
                    )
                )

        for group in groups.values():
            await self._publish(group)

    async def _ready(self, session: RouteSession, *, mode: str) -> tuple[bool, str | None]:
        session = await self.current(session)
        capability = await self.transport.capability(session)
        if capability.qualification != "verified" and not capability.wake:
            return False, capability.reason or "native_route_unverified"
        state = await self.transport.status(session)
        if state in ("not_running", "paused"):
            if not capability.wake:
                return False, "wake_unavailable"
            fresh, started, wake_state = await self.ledger.reserve_wake(session, self.clock.now())
            if fresh:
                if not await self._permit_ready():
                    # Release only this unused reservation. No native worker was started.
                    await self.ledger.wake_state(session, "available")
                    return False, "qualification_waiting"
                outcome = await self.transport.wake(session)
                if outcome != "waking":
                    await self.ledger.wake_state(session, outcome)
                    return False, self.transport.not_ready_reason(session) or outcome
            elif wake_state != "waking" or self.clock.now() - started >= 45:
                await self.ledger.wake_state(session, "wake_failed")
                return False, self.transport.not_ready_reason(session) or "wake_failed"
            return False, "waking"
        if capability.qualification != "verified":
            return False, capability.reason or "native_route_unverified"
        if state == "unknown":
            return False, "runtime_status_unknown"
        if state == "running_busy" and (mode == "queue" or not capability.insert):
            return False, "receiver_busy_queued"
        if state not in ("running_idle", "running_busy"):
            return False, "runtime_status_unknown"
        # An idle target receives the message immediately in the same conversation.
        # The worker checks this again before writing; the observer records actual mode.
        if not (capability.queue if state == "running_idle" else capability.insert):
            return False, "delivery_mode_unavailable"
        await self.ledger.wake_state(session, "available")
        return True, None

    async def tick(self) -> None:
        with self._read_scope():
            await self._tick_snapshot()

    async def _tick_snapshot(self) -> None:
        if self._lock.locked():
            return
        async with self._lock:
            tasks = await self.ledger.tasks(active=True)
            await self._observe(tasks)
            if self.guard is not None and not await self.guard.check():
                await self._notices(allow_new=False)
                return
            # Observation may have resolved a barrier. Re-read before issuing a permit.
            tasks = await self.ledger.tasks(active=True)
            transmitted: set[str] = set()
            for task in tasks:
                if (
                    task.state not in ("queued", "blocked", "waking")
                    or task.permit_id is not None
                    or not task.budget_reserved
                    or task.receiver.session_id in transmitted
                ):
                    continue
                # Do not migrate, issue or rewrite queued work from an older route.
                if (
                    MESSAGE_ENDPOINTS[task.receiver.endpoint].transport == "desktop"
                    and getattr(self.transport, "relay", None) is not None
                    and "desktop_relay_v1" not in task.anchor
                ):
                    continue
                previous = predecessor(tasks, task)
                if previous:
                    barrier = "ordering_barrier" if previous.state == "unknown" else "fifo_wait"
                    if task.reason != barrier:
                        await self.ledger.update(replace(task, state="blocked", reason=barrier))
                    continue
                try:
                    await self.current(task.sender)
                    check_route = getattr(self.transport, "check_route", None)
                    if check_route is not None:
                        check_route(task)
                    await self._allowed(task.sender, task.receiver, "source", task.anchor)
                    ready, reason = await self._ready(task.receiver, mode=task.mode)
                    if not ready:
                        if task.reason != reason:
                            await self.ledger.update(
                                replace(
                                    task,
                                    state="waking" if reason == "waking" else "blocked",
                                    reason=reason,
                                )
                            )
                        continue
                    if self.transport.is_pull(task.receiver):
                        continue
                    anchor = await self.transport.capture(task.receiver)
                    await self._allowed(task.sender, task.receiver, "receive", task.anchor)
                    if not await self._permit_ready():
                        break
                    permit_id, at = str(self.ids.new()), self.clock.now()
                    anchor = await self._bind(task, permit_id, at, anchor)
                    permit = await self.ledger.permit(task, permit_id, at, anchor)
                    transmitted.add(task.receiver.session_id)
                    try:
                        result = await self.transport.send(permit)
                        state = (
                            "awaiting_reply"
                            if result.state == "write_unconfirmed"
                            else result.state
                        )
                        await self.ledger.update(replace(permit, state=state, reason=result.reason))
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        await self.ledger.update(
                            replace(permit, state="unknown", reason="native_attempt_unknown")
                        )
                except RouteError as error:
                    if error.code == "revision_conflict":
                        continue
                    latest = await self.ledger.get(task.request_id)
                    if latest.permit_id is None and latest.reason != error.code:
                        await self.ledger.update(
                            replace(latest, state="blocked", reason=error.code)
                        )
            await self._notices()

    async def _notices(self, *, allow_new: bool = True) -> None:
        notices = await self.ledger.notices(active=True)
        if self.wake_hooks is not None:
            self.wake_hooks.prune(
                {
                    n.notification_id
                    for n in notices
                    if n.permit_id is None and n.state in ("pending", "blocked")
                }
            )
        for notice in notices:
            if notice.state == "issued" and notice.permit_id is not None:
                try:
                    delivered = (
                        False
                        if (
                            notice.delivery_channel == "claude_hook"
                            and notice.exit_reported_at is None
                        )
                        else await self.transport.notice_delivered(notice)
                    )
                except RouteError as error:
                    await self.ledger.notice_update(
                        replace(notice, state="unknown", reason=error.code)
                    )
                    continue
                if delivered:
                    await self.ledger.notice_update(replace(notice, state="delivered", reason=None))
                elif notice.permit_at is not None and self.clock.now() - (
                    notice.exit_reported_at
                    if (
                        notice.delivery_channel == "claude_hook"
                        and notice.exit_reported_at is not None
                    )
                    else notice.permit_at
                ) > (CONFIRM_SECONDS if notice.delivery_channel == "claude_hook" else 40):
                    await self.ledger.notice_update(
                        replace(notice, state="unknown", reason="notification_delivery_unconfirmed")
                    )
                continue
            if (
                not allow_new
                or notice.permit_id is not None
                or notice.state not in ("pending", "blocked")
            ):
                continue
            if any(rid in self._waiters for rid in notice.request_ids):
                continue
            if not self.supports_notice(notice.recipient):
                # Keep historical notices intact. A read can still suppress an old intent.
                continue
            if (
                self.wake_hooks is not None
                and self._wake_available()
                and self.wake_hooks.active(notice.recipient)
            ):
                continue  # A verified hook handles live Claude without requiring a receiver lease.
            try:
                await self._allowed(None, notice.recipient, "source")
                ready, reason = await self._ready(notice.recipient, mode="queue")
                if not ready:
                    if notice.reason != reason:
                        await self.ledger.notice_update(
                            replace(notice, state="blocked", reason=reason)
                        )
                    continue
                if self.transport.is_pull(notice.recipient):
                    continue
                anchor = await self.transport.capture(notice.recipient)
                await self._allowed(None, notice.recipient, "receive")
                if not await self._permit_ready():
                    return
                permit_id, at = str(self.ids.new()), self.clock.now()
                anchor = await self._bind(notice, permit_id, at, anchor)
                permit = await self.ledger.notice_permit(notice, permit_id, anchor, now=at)
                try:
                    result = await self.transport.notify(permit)
                    # A successful write is still not a receipt that the model read it.
                    await self.ledger.notice_update(
                        replace(
                            permit,
                            state="issued" if result.state == "write_unconfirmed" else result.state,
                            reason=result.reason,
                        )
                    )
                except Exception:
                    await self.ledger.notice_update(
                        replace(permit, state="unknown", reason="notification_attempt_unknown")
                    )
            except RouteError as error:
                if error.code not in ("revision_conflict", "permit_unavailable"):
                    with suppress(RouteError):
                        await self.ledger.notice_update(
                            replace(notice, state="blocked", reason=error.code)
                        )

    async def _has_claimable(self, receiver: RouteSession) -> bool:
        # A negative precheck saves an idle receiver a global scan. It never grants authority.
        if any(
            task.receiver.session_id == receiver.session_id
            and task.permit_id is None
            and task.budget_reserved
            and task.state in ("queued", "blocked", "waking")
            for task in await self.ledger.tasks(active=True, receiver=receiver.session_id)
        ):
            return True
        notices = await self.ledger.notices(active=True, recipient=receiver.session_id)
        if any(
            n.recipient.session_id == receiver.session_id
            and n.state == "issued"
            and n.delivery_channel == "claude_hook"
            for n in notices
        ):
            return False
        return any(
            notice.recipient.session_id == receiver.session_id
            and notice.permit_id is None
            and notice.state in ("pending", "blocked")
            and not any(rid in self._waiters for rid in notice.request_ids)
            and (
                self.wake_hooks is None
                or not self._wake_available()
                or self.wake_hooks.fallback_maybe(receiver, notice.notification_id)
            )
            for notice in notices
        )

    async def claim_receiver(
        self,
        receiver: RouteSession,
        owner: str,
        *,
        deadline: float | None = None,
        disconnected: Callable[[], Awaitable[bool]] | None = None,
        still_offered: Callable[[], bool] | None = None,
    ) -> RouteTask | ReplyNotice | None:
        deadline = time.monotonic() + RECEIVER_CLAIM_SECONDS if deadline is None else deadline
        if not await self._has_claimable(receiver):
            return None
        with self._read_scope():
            return await self._claim_receiver(
                receiver,
                owner,
                deadline=deadline,
                disconnected=disconnected,
                still_offered=still_offered,
            )

    async def _claim_receiver(
        self,
        receiver: RouteSession,
        owner: str,
        *,
        deadline: float | None = None,
        disconnected: Callable[[], Awaitable[bool]] | None = None,
        still_offered: Callable[[], bool] | None = None,
    ) -> RouteTask | ReplyNotice | None:
        """Finish before the caller's HTTP window; an expired claim cannot consume a permit."""
        deadline = time.monotonic() + RECEIVER_CLAIM_SECONDS if deadline is None else deadline

        async def expired() -> bool:
            if time.monotonic() >= deadline or (disconnected is not None and await disconnected()):
                return True
            # A disconnect check can yield across a profile switch. The offer check
            # runs last, with no suspension before the synchronous permit binding.
            return time.monotonic() >= deadline or (
                still_offered is not None and not still_offered()
            )

        async with claim_lock(self._lock, deadline) as acquired:
            if not acquired:
                return None
            if await expired():
                return None
            await self.current(receiver)
            if self.guard is not None and not await self.guard.check():
                return None
            tasks = await self.ledger.tasks(active=True, receiver=receiver.session_id)
            for task in tasks:
                if (
                    task.receiver.session_id != receiver.session_id
                    or task.permit_id is not None
                    or not task.budget_reserved
                    or task.state not in ("queued", "blocked", "waking")
                ):
                    continue
                if predecessor(tasks, task):
                    continue
                if await expired():
                    return None
                await self.current(task.sender)
                try:
                    await self._allowed(task.sender, receiver, "receive", task.anchor)
                except RouteError:
                    continue
                ready, _ = await self._ready(receiver, mode=task.mode)
                if not ready:
                    continue
                anchor = await self.transport.capture(receiver)
                if not await self._permit_ready() or await expired():
                    return None
                try:
                    permit_id, at = str(self.ids.new()), self.clock.now()
                    anchor = await self._bind(task, permit_id, at, anchor)
                    return await self.ledger.permit(
                        task,
                        permit_id,
                        at,
                        anchor,
                        deadline=deadline,
                        execution_owner=owner,
                    )
                except RouteError as error:
                    if error.code == "receiver_claim_expired":
                        return None
                    raise
            notices = await self.ledger.notices(
                active=True, recipient=receiver.session_id
            )
            if any(
                n.recipient.session_id == receiver.session_id
                and n.state == "issued"
                and n.delivery_channel == "claude_hook"
                for n in notices
            ):
                return None
            for notice in notices:
                if (
                    notice.recipient.session_id != receiver.session_id
                    or notice.permit_id is not None
                    or notice.state not in ("pending", "blocked")
                    or any(rid in self._waiters for rid in notice.request_ids)
                ):
                    continue
                if await expired():
                    return None
                try:
                    await self._allowed(None, receiver, "receive")
                except RouteError:
                    continue
                ready, _ = await self._ready(receiver, mode="queue")
                if not ready:
                    return None
                if (
                    self.wake_hooks is not None
                    and self._wake_available()
                    and not self.wake_hooks.fallback_ready(receiver, notice.notification_id)
                ):
                    continue
                anchor = await self.transport.capture(receiver)
                if not await self._permit_ready() or await expired():
                    return None
                try:
                    permit_id, at = str(self.ids.new()), self.clock.now()
                    anchor = await self._bind(notice, permit_id, at, anchor)
                    return await self.ledger.notice_permit(
                        notice,
                        permit_id,
                        anchor,
                        deadline=deadline,
                        execution_owner=owner,
                        now=at,
                    )
                except RouteError as error:
                    if error.code == "receiver_claim_expired":
                        return None
                    raise
        return None

    async def wake_wait(
        self,
        caller: WakeCaller,
        waiter_id: str,
        refresh: Callable[[], Awaitable[WakeCaller]],
        disconnected: Callable[[], Awaitable[bool]],
        *,
        hold_seconds: float = HOLD_SECONDS,
    ) -> dict[str, object]:
        hooks = self.wake_hooks
        if hooks is None or not self._wake_available():
            return {"state": "none"}
        deadline = time.monotonic() + hold_seconds
        waiter = None
        while True:
            async with claim_lock(self._lock, min(deadline, time.monotonic() + 2)) as acquired:
                if acquired:
                    if await disconnected():
                        if waiter is not None:
                            hooks.retire(waiter)
                        return {"state": "none"}
                    with self._read_scope():
                        fresh = await refresh()
                        if fresh.owner != caller.owner or (
                            fresh.session.session_id,
                            fresh.session.generation,
                            fresh.session.native_id,
                            fresh.session.source_path,
                            fresh.session.project_key,
                        ) != (
                            caller.session.session_id,
                            caller.session.generation,
                            caller.session.native_id,
                            caller.session.source_path,
                            caller.session.project_key,
                        ):
                            raise RouteError("runtime_identity_unverified")
                        if waiter is None:
                            waiter = hooks.register(fresh, waiter_id)
                        elif not hooks.latest(waiter):
                            return {"state": "superseded"}
                        elif hooks.register(fresh, waiter_id) is None:
                            return {"state": "none"}
                        if waiter is None:
                            return {"state": "superseded"}
                        await self.current(fresh.session)
                        if not self._wake_available() or (
                            not await self._allowed(None, fresh.session, "receive")
                        ):
                            hooks.retire(waiter)
                            return {"state": "none"}
                        notices = await self.ledger.notices(
                            active=True, recipient=fresh.session.session_id
                        )
                        pending = tuple(
                            n
                            for n in notices
                            if n.recipient.session_id == fresh.session.session_id
                            and n.recipient.generation == fresh.session.generation
                            and n.state in ("pending", "blocked")
                            and n.permit_id is None
                        )
                        outstanding = any(
                            t.sender.session_id == fresh.session.session_id
                            and t.sender.generation == fresh.session.generation
                            and t.state not in TERMINAL
                            and t.chain_id is not None
                            for t in await self.ledger.tasks(active=True)
                        )
                        if not pending and not outstanding:
                            hooks.retire(waiter)
                            return {"state": "none"}
                        issued = any(
                            n.recipient.session_id == fresh.session.session_id
                            and n.state == "issued"
                            for n in notices
                        )
                        if (
                            fresh.idle is True
                            and not issued
                            and (await self.transport.capability(fresh.session)).qualification
                            == "verified"
                        ):
                            for notice in pending:
                                if any(rid in self._waiters for rid in notice.request_ids):
                                    continue
                                await self.current(notice.recipient)
                                group = await self.ledger.reply(notice.reply_group_id)
                                tasks = tuple(
                                    [await self.ledger.get(r) for r in notice.request_ids]
                                )
                                permit_id = str(self.ids.new())
                                text, body_hash = self.codec.wake_notification(
                                    notice.notification_id,
                                    permit_id,
                                    group,
                                    tasks,
                                )
                                anchor = await self.transport.capture(fresh.session)
                                if (
                                    await disconnected()
                                    or (not await self._allowed(None, fresh.session, "receive"))
                                    or not await self._permit_ready()
                                ):
                                    hooks.retire(waiter)
                                    return {"state": "none"}
                                try:
                                    permit = await self.ledger.notice_permit(
                                        notice,
                                        permit_id,
                                        anchor,
                                        execution_owner=fresh.owner,
                                        now=self.clock.now(),
                                        deadline=deadline,
                                    )
                                except RouteError as error:
                                    if error.code == "receiver_claim_expired":
                                        return {"state": "wait"}
                                    if error.code in ("revision_conflict", "permit_unavailable"):
                                        continue
                                    raise
                                await self.ledger.notice_update(
                                    replace(
                                        permit,
                                        delivery_channel="claude_hook",
                                        wake_text=text,
                                        wake_body_sha256=body_hash,
                                        wake_waiter_id=waiter_id,
                                    )
                                )
                                hooks.retire(waiter)
                                return {
                                    "state": "permit",
                                    "notice_id": notice.notification_id,
                                    "permit_id": permit_id,
                                    "text": text,
                                }
            left = deadline - time.monotonic()
            if left <= 0:
                return {"state": "wait"}
            await asyncio.sleep(min(1.0, left))

    async def wake_exit(
        self,
        caller: WakeCaller,
        waiter_id: str,
        notice_id: str,
        permit_id: str,
        refresh: Callable[[], Awaitable[WakeCaller]],
    ) -> dict[str, object]:
        hooks = self.wake_hooks
        if hooks is None or not self._wake_available():
            raise RouteError("permit_unavailable")
        async with self._lock:
            fresh = await refresh()
            if fresh.owner != caller.owner or (
                fresh.session.session_id,
                fresh.session.generation,
            ) != (caller.session.session_id, caller.session.generation):
                raise RouteError("runtime_identity_unverified")
            caller = fresh
            notice = next(
                (n for n in await self.ledger.notices() if n.notification_id == notice_id), None
            )
            if (
                notice is None
                or notice.delivery_channel != "claude_hook"
                or notice.recipient.session_id != caller.session.session_id
                or notice.recipient.generation != caller.session.generation
                or notice.wake_waiter_id != waiter_id
                or notice.execution_owner != caller.owner
                or notice.permit_id != permit_id
            ):
                raise RouteError("permit_unavailable")
            if notice.exit_reported_at is not None:
                return {"state": "exit_recorded"}
            if (
                notice.state != "issued"
                or notice.permit_at is None
                or self.clock.now() - notice.permit_at > EXIT_SECONDS
                or caller.idle is not True
            ):
                raise RouteError("permit_unavailable")
            await self.current(caller.session)
            if (
                not self._wake_available()
                or (not await self._allowed(None, caller.session, "receive"))
                or not await self._permit_ready()
            ):
                return {"state": "none"}
            # These checks can perform I/O; do not accept a permit that expired during them.
            if self.clock.now() - notice.permit_at > EXIT_SECONDS:
                raise RouteError("permit_unavailable")
            await self.ledger.notice_update(
                replace(
                    notice,
                    exit_reported_at=self.clock.now(),
                    receiver_result=("write_unconfirmed", None),
                )
            )
            return {"state": "exit_recorded"}

    async def receiver_result(
        self,
        receiver: RouteSession,
        owner: str,
        item_id: str,
        permit_id: str,
        state: str,
        reason: str | None,
        *,
        notification: bool = False,
    ) -> None:
        await self.ledger.record_receiver_result(
            receiver, owner, item_id, permit_id, state, reason, notification=notification
        )

    def human_scan_status(self) -> dict[str, object]:
        if self.human_observer is None:
            return {"state": "unconfigured", "last_scan_at": None, "issues": []}
        status = self.human_observer.view()
        if self._human_scan_failed:
            return {**status, "state": "unavailable", "reason": "human_observer_unavailable"}
        return status

    async def _observe_human_inputs(self, observer: HumanMaintenance) -> None:
        while True:
            try:
                await observer.scan()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._human_scan_failed = True
            else:
                self._human_scan_failed = False
            await asyncio.sleep(self.poll_seconds)

    async def start(self) -> int:
        start = getattr(self.guard, "start", None)
        if start:
            await start()
        released = await self.ledger.recover()

        async def run() -> None:
            while True:
                try:
                    await self.tick()
                    self.last_error = None
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.last_error = "message_observer_unavailable"
                await asyncio.sleep(self.poll_seconds)

        self._scan = asyncio.create_task(run())
        if self.human_observer is not None:
            self._human_scan = asyncio.create_task(self._observe_human_inputs(self.human_observer))
        return released

    async def close(self) -> None:
        tasks = [task for task in (self._scan, self._human_scan) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._scan = self._human_scan = None
        close = getattr(self.guard, "close", None)
        if close:
            await close()
