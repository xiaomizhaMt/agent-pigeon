from collections.abc import Callable
from dataclasses import asdict

from fastapi import FastAPI, Request

from agent_context_hub.application.inventory import InventoryService


def inventory_routes(
    app: FastAPI, inventory: InventoryService, authorize: Callable[[Request], None]
) -> None:
    @app.post("/v1/inventory/refresh")
    async def refresh(request: Request) -> dict[str, object]:
        authorize(request)
        value = await inventory.refresh()
        return {
            **asdict(value),
            "expires_in_seconds": inventory.hub.index_ttl,
            "native_hook_enabled": False,
            "selected_archives_changed": False,
        }
