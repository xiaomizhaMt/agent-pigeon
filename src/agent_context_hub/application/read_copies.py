"""Verified archive readbacks are provenance copies, never delivery receipts."""

from typing import Protocol

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.controls import READ_OPERATIONS, ControlTicket, ReadCopyEvidence
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.sync import BoundSource, Pair

from .archives import ArchiveService
from .controls import ControlService
from .recovery_ports import RecoveryCatalog
from .sync_ports import SyncCatalog


class ReadCopyCatalog(Protocol):
    async def save(self, value: ReadCopyEvidence) -> None: ...
    async def origins(self, pair_id: str) -> frozenset[str]: ...


class ReadCopyService:
    def __init__(
        self,
        archives: ArchiveService,
        controls: ControlService,
        sync: SyncCatalog,
        recovery: RecoveryCatalog,
        catalog: ReadCopyCatalog,
    ) -> None:
        self.archives, self.controls, self.sync = archives, controls, sync
        self.recovery, self.catalog = recovery, catalog

    async def _belongs(
        self,
        ticket: ControlTicket,
        pair: Pair,
        reader: SnapshotManifest,
        bounds: tuple[BoundSource, ...],
    ) -> bool:
        if ticket.operation == "read_delivery":
            identifier = ticket.arguments.get("delivery_id")
            if not isinstance(identifier, str):
                return False
            batch = await self.sync.delivery(identifier)
            index = ticket.arguments.get("index")
            return (
                batch.pair_id == pair.pair_id
                and batch.target == reader.source.identity
                and batch.target_generation == reader.source_generation
                and ticket.arguments.get("target_session") == batch.target.session_id
                and type(index) is int
                and 0 <= index < len(batch.chunks)
            )
        snapshot = ticket.arguments.get("snapshot_id")
        if not isinstance(snapshot, str):
            return False
        manifest = await self.archives.manifest(snapshot)
        eligible = tuple(
            bound
            for bound in bounds
            if (bound.source_key, bound.generation, bound.identity)
            == (manifest.source_key, manifest.source_generation, manifest.source.identity)
        )
        if not eligible:
            return False
        anchors = {(a.ordinal, a.sha256) for bound in eligible for a in bound.anchors}
        if ticket.operation == "read":
            return (ticket.arguments.get("ordinal"), ticket.arguments.get("sha256")) in anchors
        field = "records" if ticket.operation == "read_session" else "hits"
        records = ticket.result.get(field)
        if not isinstance(records, list):
            return False
        for record in records:
            if not isinstance(record, dict):
                return False
            pointer = record if field == "records" else record.get("evidence")
            if (
                not isinstance(pointer, dict)
                or (pointer.get("ordinal"), pointer.get("sha256")) not in anchors
            ):
                return False
            if field == "hits" and pointer.get("snapshot_id") != snapshot:
                return False
        return True

    async def recognize(
        self, pair: Pair, manifest: SnapshotManifest, records: tuple[tuple[RecordInfo, bytes], ...]
    ) -> tuple[frozenset[str], frozenset[str]]:
        possible = self.controls.codec.read_results(manifest, records)
        if pair.state != "active" or not any(
            (b.identity, b.source_key, b.generation)
            == (manifest.source.identity, manifest.source_key, manifest.source_generation)
            for b in (pair.left, pair.right)
        ):
            return frozenset(), possible
        bounds = [pair.left, pair.right]
        for plan in await self.recovery.plans(pair.pair_id):
            if plan.state == "accepted":
                bounds.extend((plan.old, plan.proposed))
                if plan.other is not None:
                    bounds.append(plan.other)
        verified: set[str] = set()
        for candidate in self.controls.codec.candidates(manifest, records):
            ticket = await self.controls.catalog.get(candidate.control_id)
            if ticket is not None and ticket.operation in READ_OPERATIONS:
                possible = possible | {candidate.result_origin}
            if (
                ticket is None
                or ticket.operation not in READ_OPERATIONS
                or not self.controls.codec.matches(candidate, ticket)
            ):
                continue
            try:
                belongs = await self._belongs(ticket, pair, manifest, tuple(bounds))
            except HubError as exc:
                if exc.code != ErrorCode.NOT_FOUND:
                    raise
                belongs = False
            if belongs:
                await self.catalog.save(
                    ReadCopyEvidence(
                        pair.pair_id,
                        candidate.result_origin,
                        ticket.control_id,
                        manifest.source_key,
                        manifest.source_generation,
                        manifest.snapshot_id,
                    )
                )
                verified.add(candidate.result_origin)
        return frozenset(verified), possible - verified
