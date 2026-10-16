from typing import Protocol

from agent_context_hub.domain.message_tasks import (
    DispatchInput,
    FrozenMessage,
    MessageSource,
    MessageTask,
    WorkerResult,
    WriteTicket,
)
from agent_context_hub.domain.messaging import (
    CodexCaller,
    CompletionProof,
    MessageRecord,
    ReplyCursor,
    ReplyObservation,
    ReplyPage,
)
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot
from agent_context_hub.domain.models import ObjectRef


class TaskCodec(Protocol):
    @property
    def requires_idle_proof(self) -> bool: ...
    def fingerprint(self, value: DispatchInput) -> str: ...
    def freeze(self, task: MessageTask, round_number: int) -> FrozenMessage: ...
    def observe(
        self,
        task: MessageTask,
        records: tuple[MessageRecord, ...],
        now: float,
        completion: CompletionProof | None = None,
    ) -> ReplyObservation: ...
    def page(self, task: MessageTask, cursor: ReplyCursor | None, limit: int) -> ReplyPage: ...


class TaskLedger(Protocol):
    async def find(
        self, caller: CodexCaller, request_key: str, fingerprint: str
    ) -> MessageTask | None: ...
    async def get(self, request_id: str) -> MessageTask: ...
    async def create(self, task: MessageTask) -> MessageTask: ...
    async def queued(self, binding_id: str) -> MessageTask | None: ...
    async def claim(
        self,
        request_id: str,
        claim_id: str,
        instance: str,
        source: MessageSource,
        receiver: ReceiverSnapshot,
        now: float,
    ) -> MessageTask | None: ...
    async def permit(
        self, task: MessageTask, permit_id: str, now: float, deadline: float | None = None
    ) -> WriteTicket | None: ...
    async def report(self, request_id: str, claim_id: str, result: WorkerResult) -> MessageTask: ...
    async def unsent(
        self, task: MessageTask, reason: str, *, busy: bool = False
    ) -> MessageTask: ...
    async def observed(
        self, task: MessageTask, value: ReplyObservation, evidence: ObjectRef | None
    ) -> MessageTask: ...
    async def abandon(self, request_id: str, revision: int) -> MessageTask: ...
    async def pending(self) -> tuple[MessageTask, ...]: ...
    async def recover(self) -> None: ...


class TaskEvidence(Protocol):
    async def completion(
        self, task: MessageTask, records: tuple[MessageRecord, ...], now: float
    ) -> CompletionProof | None: ...
    async def capture(self, receiver: ReceiverSnapshot) -> MessageSource: ...
    async def unchanged(self, source: MessageSource, receiver: ReceiverSnapshot) -> bool: ...
    async def records(self, task: MessageTask) -> tuple[MessageRecord, ...]: ...
    async def preserve(self, records: tuple[MessageRecord, ...]) -> ObjectRef: ...
    async def verify(self, evidence: ObjectRef) -> None: ...


class MessageWorker(Protocol):
    async def run(self, ticket: WriteTicket) -> WorkerResult:
        """One child process; cancellation/timeout cannot restart it or terminate the MCP."""
        ...


class DispatchPolicy(Protocol):
    def enabled(self) -> bool: ...
    def deadline(self) -> float | None: ...
    def validate(
        self,
        caller: CodexCaller,
        value: DispatchInput,
        receiver: ReceiverSnapshot,
        sender_project_id: str,
    ) -> None: ...
    def validate_task(self, task: MessageTask) -> None: ...
    def scope(self) -> str: ...
