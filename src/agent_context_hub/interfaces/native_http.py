from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.native_flow import NativeFlow
from agent_context_hub.application.native_identity import NativeIdentityService
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.native_hooks import HookEvent


class NativeEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_id: Annotated[str, Field(min_length=1, max_length=128)]
    scope_id: Annotated[str, Field(min_length=1, max_length=128)]
    endpoint: Literal["codex", "claude"]
    session_id: Annotated[str, Field(min_length=1, max_length=512)]
    transcript_path: Annotated[str, Field(min_length=1, max_length=32767)]
    desktop_id: Annotated[str | None, Field(max_length=512)] = None
    log_id: Annotated[str | None, Field(max_length=512)] = None
    event_name: Literal["UserPromptSubmit"] = "UserPromptSubmit"


def native_routes(
    app: FastAPI,
    native: NativeIdentityService,
    authorize: Callable[[Request], None],
    flow: NativeFlow | None = None,
) -> None:
    def event(data: NativeEventInput) -> HookEvent:
        try:
            identifier = str(UUID(data.event_id))
        except ValueError as exc:
            raise HubError(ErrorCode.INVALID_INPUT) from exc
        return HookEvent(
            identifier,
            data.scope_id,
            data.endpoint,
            data.session_id,
            data.transcript_path,
            data.desktop_id,
            data.log_id,
            data.event_name,
        )

    @app.post("/v1/native/trigger")
    async def trigger(data: NativeEventInput, request: Request) -> dict[str, object]:
        authorize(request)
        if flow is None:
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        return asdict(await flow.handle(event(data)))

    @app.post("/v1/native/observe")
    async def observe(data: NativeEventInput, request: Request) -> dict[str, object]:
        authorize(request)
        value = await native.observe(event(data))
        return {
            "status": "observed" if value else "outside_scope",
            "observation_id": value.observation_id if value else None,
            "body_receipt": False,
            "permission_to_submit": False,
        }
