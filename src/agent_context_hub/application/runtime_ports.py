from typing import Protocol

from agent_context_hub.domain.archive import RecordInfo, SnapshotManifest
from agent_context_hub.domain.runtime_identity import ProbeEvidence, RuntimeProbe


class ProbeCatalog(Protocol):
    async def get(self, probe_id: str) -> RuntimeProbe: ...
    async def latest(self, pair_id: str, purpose: str) -> RuntimeProbe | None: ...
    async def for_source(self, source_key: str) -> tuple[RuntimeProbe, ...]: ...
    async def save(self, probe: RuntimeProbe, expected: int | None) -> None: ...


class ProbeCodec(Protocol):
    def instruction(self, probe_id: str) -> tuple[str, str, str, str]: ...
    def evidence(
        self,
        manifest: SnapshotManifest,
        records: tuple[tuple[RecordInfo, bytes], ...],
        probes: tuple[RuntimeProbe, ...],
    ) -> tuple[ProbeEvidence, ...]: ...
