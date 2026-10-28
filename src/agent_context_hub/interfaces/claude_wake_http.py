"""Hook-token endpoints bound to the real local hook process, never a model-supplied PID."""

from collections.abc import Callable
from typing import Annotated

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.session_messaging import SessionMessaging
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_routes import RouteError
from agent_context_hub.infrastructure.runtime.route_caller import RouteCallerVerifier

UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
Identifier = Annotated[str, Field(pattern=UUID)]


class WaitInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session_id: Identifier
    waiter_id: Identifier
    stop_hook_active: bool


class ExitInput(WaitInput):
    notice_id: Identifier
    permit_id: Identifier


def routes(
    app: FastAPI,
    service: SessionMessaging | None,
    verifier: RouteCallerVerifier | None,
    authorize: Callable[[Request], None],
) -> None:
    def available(request: Request) -> tuple[SessionMessaging, RouteCallerVerifier, int]:
        authorize(request)
        if request.headers.get("origin") is not None:
            raise HubError(ErrorCode.AUTHENTICATION)
        if service is None or verifier is None or request.client is None:
            raise RouteError("service_unavailable")
        return service, verifier, request.client.port

    @app.post("/v2/messaging/claude-wake/wait")
    async def wait(data: WaitInput, request: Request) -> dict[str, object]:
        engine, identity, port = available(request)
        caller = await identity.wake(port, data.session_id)
        return await engine.wake_wait(
            caller,
            data.waiter_id,
            lambda: identity.wake(port, data.session_id),
            request.is_disconnected,
        )

    @app.post("/v2/messaging/claude-wake/exit")
    async def report(data: ExitInput, request: Request) -> dict[str, object]:
        engine, identity, port = available(request)
        caller = await identity.wake(port, data.session_id)
        return await engine.wake_exit(
            caller,
            data.waiter_id,
            data.notice_id,
            data.permit_id,
            lambda: identity.wake(port, data.session_id),
        )
