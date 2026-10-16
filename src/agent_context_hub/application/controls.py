from typing import Protocol

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.controls import (
    MESSAGE_OPERATIONS,
    READ_OPERATIONS,
    ControlCandidate,
    ControlTicket,
)

from .service import HubService


class ControlCatalog(Protocol):
    async def save(self, ticket: ControlTicket) -> None: ...
    async def get(self, control_id: str) -> ControlTicket | None: ...


class ControlCodec(Protocol):
    def commands(self, operation: str, arguments: dict[str, object]) -> tuple[str, ...]: ...
    def candidates(
        self, manifest: SnapshotManifest, records: tuple[tuple[RecordInfo, bytes], ...]
    ) -> tuple[ControlCandidate, ...]: ...
    def matches(self, candidate: ControlCandidate, ticket: ControlTicket) -> bool: ...
    def read_results(
        self, manifest: SnapshotManifest, records: tuple[tuple[RecordInfo, bytes], ...]
    ) -> frozenset[str]: ...


class ControlService:
    def __init__(self, hub: HubService, catalog: ControlCatalog, codec: ControlCodec) -> None:
        self.hub, self.catalog, self.codec = hub, catalog, codec

    async def emit(
        self,
        transport: str,
        operation: str,
        arguments: dict[str, object],
        result: dict[str, object],
    ) -> dict[str, object]:
        ticket = ControlTicket(
            self.hub.ids.new(),
            transport,
            operation,
            arguments,
            result,
            self.hub.clock.now(),
            self.codec.commands(operation, arguments),
        )
        await self.catalog.save(ticket)
        return {
            **result,
            "_ach_control": {"format": "ach.control/1", "control_id": ticket.control_id},
        }

    async def origins(
        self, manifest: SnapshotManifest, records: tuple[tuple[RecordInfo, bytes], ...]
    ) -> frozenset[str]:
        result: set[str] = set()
        for candidate in self.codec.candidates(manifest, records):
            ticket = await self.catalog.get(candidate.control_id)
            if (
                ticket is not None
                and ticket.operation not in READ_OPERATIONS
                and ticket.operation not in MESSAGE_OPERATIONS
                and self.codec.matches(candidate, ticket)
            ):
                result.update((candidate.call_origin, candidate.result_origin))
        return frozenset(result)
