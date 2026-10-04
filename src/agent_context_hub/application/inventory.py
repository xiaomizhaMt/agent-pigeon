from typing import Protocol

from agent_context_hub.domain.inventory import InventoryRead

from .service import HubService


class InventoryPort(Protocol):
    async def inventory(self) -> InventoryRead: ...


class InventoryService:
    def __init__(self, hub: HubService, reader: InventoryPort) -> None:
        self.hub, self.reader = hub, reader

    async def refresh(self) -> InventoryRead:
        value = await self.reader.inventory()
        await self.hub.set_inventory(value)
        return value
