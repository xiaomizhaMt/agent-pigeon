from typing import Protocol

from agent_context_hub.domain.messaging import MessageBinding
from agent_context_hub.domain.messaging_peers import MemberApproval, PeerDescriptor


class PeerCatalog(Protocol):
    async def members(self) -> tuple[MemberApproval, ...]: ...
    async def bindings(self) -> tuple[MessageBinding, ...]: ...
    async def save_member(self, value: MemberApproval, previous_revision: int) -> None:
        """CAS the decision and disable this actor's old bindings in the same transaction."""
        ...

    async def save_binding(self, value: MessageBinding, previous_revision: int) -> None: ...


class PeerMetadata(Protocol):
    async def identify(self, endpoint: str, actor_id: str) -> PeerDescriptor: ...


class LeaseDigests(Protocol):
    def matches(self, secret: bytes, expected: str) -> bool: ...
