"""Shared service lifecycle and metadata; no pairing or submission-gate state."""

from typing import Protocol

from .core_ports import Clock, Diagnostics, Identifiers


class StateConnection(Protocol):
    async def open(self) -> None: ...
    async def metadata(self) -> tuple[str, int]: ...
    async def close(self) -> None: ...


class HubService:
    def __init__(
        self,
        state: StateConnection,
        clock: Clock,
        ids: Identifiers,
        diagnostics: Diagnostics,
    ) -> None:
        self.state, self.clock, self.ids, self.diagnostics = state, clock, ids, diagnostics

    def _log(self, event: str, **identifiers: str | int) -> None:
        try:
            self.diagnostics.record(event, **identifiers)
        except Exception:
            pass

    async def start(self) -> None:
        await self.state.open()

    async def metadata(self) -> tuple[str, int]:
        return await self.state.metadata()

    async def close(self) -> None:
        await self.state.close()
