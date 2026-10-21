"""One-shot task orchestration. Waiting and observing never submit or retry a message."""

import asyncio
from contextlib import suppress

from agent_context_hub.domain.errors import ErrorCode as E
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_tasks import (
    UNCLAIMED_SECONDS,
    DispatchInput,
    MessageTask,
    ReceiverReadiness,
    TaskView,
    WorkerResult,
    WriteTicket,
    owned,
    task_view,
)
from agent_context_hub.domain.messaging import (
    MAX_REPLY_PAGE_BYTES,
    CodexCaller,
    MessageReceipt,
    MessageState,
    ReplyCursor,
    ReplyObservation,
    ReplyPage,
    wait_budget,
)
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot

from .message_task_ports import DispatchPolicy, TaskCodec, TaskEvidence, TaskLedger
from .messaging_peers import MessagingPeers

S = MessageState
OBSERVABLE = (
    S.CLAIMED,
    S.UNKNOWN_AFTER_CLAIM,
    S.WRITE_UNCONFIRMED,
    S.DELIVERED,
    S.REPLY_PENDING,
    S.COMPLETION_UNCONFIRMED,
)


class MessagingService:
    def __init__(
        self,
        peers: MessagingPeers,
        ledger: TaskLedger,
        evidence: TaskEvidence,
        codec: TaskCodec,
        *,
        dispatch_enabled: bool = False,
        poll_seconds: float = 2,
        policy: DispatchPolicy | None = None,
    ) -> None:
        self.peers, self.ledger, self.evidence, self.codec = peers, ledger, evidence, codec
        self._dispatch_enabled = dispatch_enabled
        self.policy = policy
        self.poll_seconds = poll_seconds
        self._observer: asyncio.Task[None] | None = None
        self._scan_lock = asyncio.Lock()

    @property
    def dispatch_enabled(self) -> bool:
        return self.policy.enabled() if self.policy is not None else self._dispatch_enabled

    @property
    def validation_scope(self) -> str:
        return self.policy.scope() if self.policy else "unqualified"

    async def dispatch(self, caller: CodexCaller, value: DispatchInput) -> TaskView:
        fingerprint = self.codec.fingerprint(value)
        old = await self.ledger.find(caller, value.request_key, fingerprint)
        if old is not None:
            return task_view(old)
        if not self.dispatch_enabled:
            raise HubError(E.MESSAGE_DISPATCH_DISABLED)
        context = await self.peers.dispatch_context(caller, value.binding_id)
        if self.policy:
            self.policy.validate(caller, value, context.receiver, context.sender.project_id)
        receipt = MessageReceipt(
            self.peers.ids.new(),
            value.request_key,
            value.binding_id,
            context.binding.revision,
            caller,
            context.receiver.identity,
            self.peers.ids.new(),
            None,
            S.CREATED,
        )
        task = MessageTask(
            receipt,
            value,
            fingerprint,
            context.binding,
            context.sender,
            context.receiver,
            self.peers.clock.now(),
        )
        self.codec.freeze(task, 1)  # Validate the complete frame before reserving anything.
        return task_view(await self.ledger.create(task))

    async def _receiver_auth(
        self,
        binding_id: str,
        lease_id: str,
        secret: bytes,
        current: ReceiverSnapshot,
        instance_id: str,
        *,
        allow_inactive: bool = False,
    ) -> None:
        if not allow_inactive and not self.dispatch_enabled:
            raise HubError(E.MESSAGE_DISPATCH_DISABLED)
        await self.peers.authenticate_lease(binding_id, lease_id, secret, current, instance_id)

    async def claim(
        self,
        binding_id: str,
        lease_id: str,
        secret: bytes,
        readiness: ReceiverReadiness,
        instance_id: str,
    ) -> MessageTask | None:
        await self._receiver_auth(binding_id, lease_id, secret, readiness.snapshot, instance_id)
        task = await self.ledger.queued(binding_id)
        if task is None:
            return None
        now = self.peers.clock.now()
        if not 0 <= now - task.created_at <= UNCLAIMED_SECONDS:
            await self.ledger.unsent(task, "unclaimed_expired")
            return None
        if readiness.idle is not True:
            await self.ledger.unsent(
                task,
                "receiver_busy" if readiness.idle is False else "idle_unverified",
                busy=readiness.idle is False,
            )
            return None
        try:
            context = await self.peers.dispatch_context(task.receipt.caller, binding_id)
            if self.policy:
                self.policy.validate(
                    task.receipt.caller, task.input, readiness.snapshot, context.sender.project_id
                )
            if context.receiver.runtime != task.receiver.runtime:
                raise HubError(E.RUNTIME_IDENTITY_CHANGED)
            source = await self.evidence.capture(task.receiver)
            if not readiness.permits(source, self.peers.clock.now()):
                await self.ledger.unsent(task, "idle_not_fresh")
                return None
            return await self.ledger.claim(
                task.receipt.request_id,
                self.peers.ids.new(),
                instance_id,
                source,
                readiness.snapshot,
                self.peers.clock.now(),
            )
        except HubError as error:
            await self.ledger.unsent(task, error.code.value)
            raise

    async def permit(
        self,
        request_id: str,
        claim_id: str,
        lease_id: str,
        secret: bytes,
        readiness: ReceiverReadiness,
        instance_id: str,
    ) -> WriteTicket | None:
        task = await self.ledger.get(request_id)
        await self._receiver_auth(
            task.binding.binding_id, lease_id, secret, readiness.snapshot, instance_id
        )
        if task.claim_id != claim_id or task.claim_instance != instance_id:
            raise HubError(E.AUTHENTICATION)
        if task.permit_id is not None or task.receipt.state != S.CLAIMED:
            return None
        try:
            context = await self.peers.dispatch_context(
                task.receipt.caller, task.binding.binding_id
            )
            if self.policy:
                self.policy.validate(
                    task.receipt.caller, task.input, readiness.snapshot, context.sender.project_id
                )
            if context.receiver.runtime != task.receiver.runtime or task.source is None:
                raise HubError(E.RUNTIME_IDENTITY_CHANGED)
            if not readiness.permits(
                task.source, self.peers.clock.now()
            ) or not await self.evidence.unchanged(task.source, task.receiver):
                await self.ledger.report(
                    request_id, claim_id, WorkerResult("not_sent", "busy_before_write")
                )
                return None
            return await self.ledger.permit(
                task,
                self.peers.ids.new(),
                self.peers.clock.now(),
                self.policy.deadline() if self.policy else None,
            )
        except HubError:
            # No permit was emitted by this path. Do not override a permit from another call.
            current = await self.ledger.get(request_id)
            if current.permit_id is None:
                await self.ledger.report(
                    request_id, claim_id, WorkerResult("not_sent", "binding_changed")
                )
            raise

    async def report(
        self,
        request_id: str,
        claim_id: str,
        lease_id: str,
        secret: bytes,
        current: ReceiverSnapshot,
        instance_id: str,
        result: WorkerResult,
    ) -> TaskView:
        task = await self.ledger.get(request_id)
        await self._receiver_auth(
            task.binding.binding_id, lease_id, secret, current, instance_id, allow_inactive=True
        )
        if (
            task.claim_instance != instance_id
            or task.receiver.runtime != current.runtime
            or task.claim_id != claim_id
        ):
            raise HubError(E.AUTHENTICATION)
        return task_view(await self.ledger.report(request_id, claim_id, result))

    async def receipt(self, caller: CodexCaller, request_id: str) -> TaskView:
        task = await self.ledger.get(request_id)
        owned(task, caller)
        return task_view(task)

    async def historical_receipt(self, request_id: str) -> TaskView:
        """Authenticated panel history; never renews a lease or resumes observation."""
        return task_view(await self.ledger.get(request_id))

    async def historical_reply(
        self, request_id: str, cursor: ReplyCursor | None = None, limit: int = MAX_REPLY_PAGE_BYTES
    ) -> ReplyPage:
        task = await self.ledger.get(request_id)
        if task.evidence_object is None:
            raise HubError(E.MESSAGE_PENDING)
        await self.evidence.verify(task.evidence_object)
        return self.codec.page(task, cursor, limit)

    async def await_reply(
        self, caller: CodexCaller, request_id: str, seconds: int = 40
    ) -> TaskView:
        wait_budget(seconds)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            value = await self.receipt(caller, request_id)
            if not value.receipt.state.holds_receiver_slot or loop.time() >= deadline:
                return value
            # Cancelling this wait cannot cancel the separate observer or a granted write.
            await asyncio.sleep(min(self.poll_seconds, deadline - loop.time()))

    async def read_reply(
        self,
        caller: CodexCaller,
        request_id: str,
        cursor: ReplyCursor | None = None,
        limit: int = MAX_REPLY_PAGE_BYTES,
    ) -> ReplyPage:
        task = await self.ledger.get(request_id)
        owned(task, caller)
        if task.evidence_object is None:
            raise HubError(E.MESSAGE_PENDING)
        await self.evidence.verify(task.evidence_object)
        return self.codec.page(task, cursor, limit)

    async def abandon(self, request_id: str, revision: int) -> TaskView:
        return task_view(await self.ledger.abandon(request_id, revision))

    async def pending(self) -> tuple[TaskView, ...]:
        return tuple(task_view(task) for task in await self.ledger.pending())

    async def scan_once(self) -> None:
        async with self._scan_lock:
            for task in await self.ledger.pending():
                now = self.peers.clock.now()
                if task.receipt.state == S.CREATED:
                    if not 0 <= now - task.created_at <= UNCLAIMED_SECONDS:
                        await self.ledger.unsent(task, "unclaimed_expired")
                    continue
                if task.permit_id is None:
                    if (
                        task.receipt.state == S.CLAIMED
                        and task.claimed_at is not None
                        and now - task.claimed_at > 10
                    ):
                        assert task.claim_id is not None
                        await self.ledger.report(
                            task.receipt.request_id,
                            task.claim_id,
                            WorkerResult("unknown_after_claim", "worker_timeout"),
                        )
                    continue
                if task.receipt.state not in OBSERVABLE:
                    continue
                try:
                    records = await self.evidence.records(task)
                    completion = (
                        await self.evidence.completion(task, records, self.peers.clock.now())
                        if self.codec.requires_idle_proof
                        else None
                    )
                    observation = self.codec.observe(
                        task, records, self.peers.clock.now(), completion
                    )
                    archived = await self.evidence.preserve(records) if observation.reply else None
                    await self.ledger.observed(task, observation, archived)
                except HubError as error:
                    if error.code == E.SOURCE_UNSTABLE:
                        continue
                    await self.ledger.observed(
                        task,
                        ReplyObservation(
                            task.receipt.request_id, S.INTERRUPTED_UNKNOWN, error.code.value
                        ),
                        None,
                    )

    async def _observe_loop(self) -> None:
        while True:
            try:
                await self.scan_once()
            except HubError:
                # Storage failures cannot release slots or cause transport retries.
                pass
            await asyncio.sleep(self.poll_seconds)

    async def start(self) -> None:
        if self._observer is None:
            await self.ledger.recover()
            self._observer = asyncio.create_task(self._observe_loop())

    async def close(self) -> None:
        if self._observer is not None:
            self._observer.cancel()
            with suppress(asyncio.CancelledError):
                await self._observer
            self._observer = None
