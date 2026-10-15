"""B1 ports; concrete storage, receiver enrollment and dispatch follow in B1.2/3."""

from typing import Protocol

from agent_context_hub.domain.messaging import (
    CompletionProof,
    MessageBinding,
    MessageReceipt,
    MessageRecord,
    ObserveRequest,
    ReceiverIdentity,
    ReceiverLease,
)


class MessageBindings(Protocol):
    async def get(self, binding_id: str) -> MessageBinding: ...


class MessageLedger(Protocol):
    async def get(self, request_id: str) -> MessageReceipt: ...

    async def claim_once(self, receipt: MessageReceipt) -> MessageReceipt:
        """One transaction: recheck binding, global receiver slot, idempotency and budget.

        Derive keys from receipt.round_key and receipt.receiver_slot_key,
        never from a separately supplied turn, binding revision or process PID.
        Same-key duplicates return the old receipt, not a new claim. A claim is
        durable before native I/O and never refunded or retried after uncertainty.
        """
        ...


class ReceiverLeases(Protocol):
    async def current(self, desktop_id: str) -> ReceiverLease | None: ...
    async def authenticate(
        self,
        lease_id: str,
        presented_lease_token: bytes,
        current: ReceiverIdentity,
        service_instance_id: str,
        binding: MessageBinding,
    ) -> bool:
        """Verify metadata and the memory-only lease token against its stored hash.

        This is not the Claude messaging token. Neither native messaging
        credentials nor pipe addresses may be passed to this Hub-side port.
        """
        ...


class MessageEvidence(Protocol):
    async def records(self, request: ObserveRequest) -> tuple[MessageRecord, ...]:
        """Read only the selected source/generation after its frozen anchor."""
        ...

    async def completion(self, request: ObserveRequest) -> CompletionProof | None:
        """Return only a qualified native completion proof, not an end_turn guess."""
        ...
