from fastapi import Request

from agent_context_hub.application.controls import ControlService


async def control_response(
    controls: ControlService | None,
    request: Request,
    operation: str,
    arguments: dict[str, object],
    value: dict[str, object],
) -> dict[str, object]:
    transport = request.headers.get("x-ach-control")
    if controls is None or transport not in ("cli", "mcp"):
        return value
    return await controls.emit(transport, operation, arguments, value)
