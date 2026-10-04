from typing import Protocol

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.recovery import InheritanceDifference, NativeRecovery, OriginAlias
from agent_context_hub.domain.sync import Delivery, Pair, SyncDecision


class RecoveryCatalog(Protocol):
    async def plans(self, pair_id: str) -> tuple[NativeRecovery, ...]: ...
    async def get(self, recovery_id: str) -> NativeRecovery: ...
    async def save(self, plan: NativeRecovery, expected: int | None) -> None: ...
    async def aliases(
        self, pair_id: str, source_key: str, generation: str
    ) -> tuple[OriginAlias, ...]: ...
    async def apply(
        self,
        plan: NativeRecovery,
        expected: int,
        pair: Pair,
        expected_pair: int,
        retired: tuple[Delivery, ...],
        decision: SyncDecision,
    ) -> None: ...


class InheritanceCodec(Protocol):
    def differences(
        self,
        old: SnapshotManifest,
        old_records: tuple[tuple[RecordInfo, bytes], ...],
        new: SnapshotManifest,
        new_records: tuple[tuple[RecordInfo, bytes], ...],
    ) -> tuple[InheritanceDifference, ...]: ...

    def aliases(
        self,
        old: SnapshotManifest,
        old_records: tuple[RecordInfo, ...],
        new: SnapshotManifest,
        new_records: tuple[RecordInfo, ...],
        *,
        prefix_inherited: bool = False,
    ) -> tuple[OriginAlias, ...]: ...
