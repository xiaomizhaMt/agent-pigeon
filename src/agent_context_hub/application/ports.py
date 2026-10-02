from dataclasses import dataclass
from typing import Protocol

from agent_context_hub.domain.gating import GateProject, GateSnapshot
from agent_context_hub.domain.models import (
    ByteRange,
    NativeIdentity,
    ObjectRef,
    Receipt,
    RequestId,
    ReviewRequest,
    SourceSession,
    UserDecision,
)


@dataclass(frozen=True)
class SourceChunk:
    source_generation: str
    start: int
    captured_end: int
    complete_end: int
    raw: bytes


class SourcePort(Protocol):
    async def list_sessions(self) -> tuple[SourceSession, ...]: ...

    async def read_chunk(
        self, source: SourceSession, start: int, upper_bound: int
    ) -> SourceChunk: ...


@dataclass(frozen=True)
class TargetCapabilities:
    identity: NativeIdentity
    notices_supported: bool
    body_evidence_supported: bool


class TargetPort(Protocol):
    async def probe(self, identity: NativeIdentity) -> TargetCapabilities: ...

    async def receipts(self, identity: NativeIdentity) -> tuple[Receipt, ...]: ...


class ArchivePort(Protocol):
    async def put(self, body: bytes) -> ObjectRef: ...

    async def read(self, reference: ObjectRef, byte_range: ByteRange | None = None) -> bytes: ...


@dataclass(frozen=True)
class StateView:
    store_id: str
    generation: int
    requests: tuple[ReviewRequest, ...]
    projects: tuple[GateProject, ...]


class StatePort(Protocol):
    async def open(self) -> None: ...

    async def view(self) -> StateView: ...

    async def create_request(self, request: ReviewRequest, generation: int) -> None: ...

    async def decide(self, decision: UserDecision, generation: int) -> ReviewRequest: ...

    async def get_request(self, request_id: RequestId) -> ReviewRequest: ...

    async def close(self) -> None: ...


class GateIndexPort(Protocol):
    async def publish(self, snapshot: GateSnapshot) -> None: ...


class Clock(Protocol):
    def now(self) -> float: ...


class Identifiers(Protocol):
    def new(self) -> str: ...


class Diagnostics(Protocol):
    def record(self, event: str, **identifiers: str | int) -> None: ...
