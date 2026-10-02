import json
from dataclasses import asdict

from agent_context_hub.domain.gating import GateSnapshot
from agent_context_hub.infrastructure.runtime.codec import gate_snapshot
from agent_context_hub.infrastructure.runtime.files import atomic_write, finish_io, json_bytes
from agent_context_hub.infrastructure.runtime.paths import StoreLayout


class FileGateIndex:
    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout
        self.path = layout.child("gate.json")

    async def publish(self, snapshot: GateSnapshot) -> None:
        await finish_io(lambda: atomic_write(self.layout, self.path, json_bytes(asdict(snapshot))))

    def read(self) -> GateSnapshot:
        with self.path.open("rb") as source:
            raw = source.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("index_too_large")
        return gate_snapshot(json.loads(raw.decode("utf-8", errors="strict")))
