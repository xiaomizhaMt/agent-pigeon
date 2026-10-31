import hmac
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from importlib.resources import files
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.application.browsing import BrowseService
from agent_context_hub.application.controls import ControlService
from agent_context_hub.application.inventory import InventoryService
from agent_context_hub.application.legacy import LegacyService
from agent_context_hub.application.messaging import MessagingService
from agent_context_hub.application.messaging_peers import MessagingPeers
from agent_context_hub.application.native_flow import NativeFlow
from agent_context_hub.application.native_identity import NativeIdentityService
from agent_context_hub.application.recovery import RecoveryService
from agent_context_hub.application.service import HubService
from agent_context_hub.application.session_messaging import SessionMessaging
from agent_context_hub.application.sync import SyncService
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.models import RequestId
from agent_context_hub.infrastructure.client_projects import metadata_scope
from agent_context_hub.infrastructure.runtime.message_contexts import MessageContexts
from agent_context_hub.infrastructure.runtime.route_caller import RouteCallerVerifier
from agent_context_hub.infrastructure.runtime.route_profiles import RouteProfiles
from agent_context_hub.infrastructure.storage.message_receivers import MessageReceivers

from .control_response import control_response
from .messages import message
from .messaging_http import PeerVerifier, messaging_routes
from .session_messages_http import session_message_routes


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: Annotated[str, Field(min_length=32, max_length=128)]


class DecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: Annotated[int, Field(ge=1)]
    choice: Literal["confirm", "dismiss"]


def _matches(provided: str | None, expected: str) -> bool:
    try:
        return provided is not None and hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        )
    except UnicodeEncodeError:
        return False


def create_app(
    service: HubService,
    *,
    token: str,
    csrf: str,
    instance_id: str,
    port: int,
    on_shutdown: Callable[[], None] | None = None,
    archives: ArchiveService | None = None,
    sync: SyncService | None = None,
    browsing: BrowseService | None = None,
    store_directory: str | None = None,
    inventory: InventoryService | None = None,
    native_identity: NativeIdentityService | None = None,
    hook_token: str | None = None,
    native_flow: NativeFlow | None = None,
    controls: ControlService | None = None,
    recovery: RecoveryService | None = None,
    legacy: LegacyService | None = None,
    messaging: MessagingPeers | None = None,
    peer_verifier: PeerVerifier | None = None,
    message_tasks: MessagingService | None = None,
    session_messaging: SessionMessaging | None = None,
    route_verifier: RouteCallerVerifier | None = None,
    route_receivers: MessageReceivers | None = None,
    route_contexts: MessageContexts | None = None,
    route_profiles: RouteProfiles | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    cookie = f"ach_{instance_id.replace('-', '')}"
    host = f"127.0.0.1:{port}"
    origin = f"http://{host}"

    @app.middleware("http")
    async def local_boundary(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.headers.get("host") != host:
            return JSONResponse({"code": "invalid_host"}, status_code=400)
        origin = request.headers.get("origin")
        if origin is not None and origin != f"http://{host}":
            return JSONResponse({"code": "invalid_origin"}, status_code=403)
        # Dispatch carries a task plus MCP metadata; other writes remain small controls.
        if request.method == "POST":
            try:
                length = int(request.headers.get("content-length", "0"))
            except ValueError:
                return JSONResponse({"code": "invalid_input"}, status_code=400)
            limit = 65_536 if request.url.path == "/v2/messaging/mcp/dispatch_task" else 16_384
            if length > limit or request.headers.get("transfer-encoding"):
                return JSONResponse({"code": "input_too_large"}, status_code=413)
        legacy_parts = request.url.path.strip("/").split("/")
        legacy_read = (
            len(legacy_parts) == 5
            and legacy_parts[:3] == ["v1", "messaging", "tasks"]
            and legacy_parts[4] in ("receipt", "reply")
        )
        if (
            request.method == "POST"
            and request.url.path.startswith("/v1/messaging/")
            and not legacy_read
        ):
            try:
                authorize(request)
            except HubError:
                return JSONResponse({"code": "authentication"}, status_code=403)
            return JSONResponse(
                {"code": "retired_api", "replacement": "/v2/messaging"}, status_code=410
            )
        with metadata_scope():
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def authorize(request: Request) -> None:
        # Explicit CLI/MCP credentials do not depend on browser ambient authority.
        if _matches(request.headers.get("x-ach-token"), token):
            return
        if not _matches(request.cookies.get(cookie), token):
            raise HubError(ErrorCode.AUTHENTICATION)
        # Keep cookie protection uniform, including read-shaped POST operations.
        # User decisions still use panel_authorize directly and remain panel-only.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            panel_authorize(request)

    def panel_authorize(request: Request) -> None:
        if (
            request.headers.get("origin") != origin
            or not _matches(request.cookies.get(cookie), token)
            or not _matches(request.headers.get("x-ach-csrf"), csrf)
        ):
            raise HubError(ErrorCode.AUTHENTICATION)

    def hook_authorize(request: Request) -> None:
        if hook_token is None or not _matches(request.headers.get("x-ach-hook-token"), hook_token):
            raise HubError(ErrorCode.AUTHENTICATION)

    def mcp_authorize(request: Request) -> None:
        if (
            not _matches(request.headers.get("x-ach-token"), token)
            or request.headers.get("x-ach-control") != "mcp"
            or request.headers.get("origin") is not None
        ):
            raise HubError(ErrorCode.AUTHENTICATION)

    @app.exception_handler(HubError)
    async def known_error(request: Request, error: HubError) -> JSONResponse:
        statuses = {
            ErrorCode.AUTHENTICATION: 403,
            ErrorCode.NOT_FOUND: 404,
            ErrorCode.SNAPSHOT_PRUNED: 410,
            ErrorCode.INVALID_INPUT: 400,
            ErrorCode.STALE_DECISION: 409,
            ErrorCode.RUNTIME_IDENTITY_REQUIRED: 409,
            ErrorCode.RUNTIME_IDENTITY_CHANGED: 409,
            ErrorCode.RUNTIME_IDENTITY_UNVERIFIED: 409,
            ErrorCode.PROJECT_UNKNOWN: 409,
            ErrorCode.PROJECT_MISMATCH: 409,
            ErrorCode.PROJECT_AMBIGUOUS: 409,
            ErrorCode.PROJECT_CHANGED: 409,
            ErrorCode.PROJECT_DIRECTORY_CONFIRMATION: 409,
            ErrorCode.HISTORY_CONFIRMATION: 409,
            ErrorCode.CANDIDATE_UNVERIFIED: 409,
            ErrorCode.CODEX_INVENTORY_UNAVAILABLE: 409,
            ErrorCode.CLAUDE_INVENTORY_UNAVAILABLE: 409,
            ErrorCode.INVENTORY_TIMEOUT: 409,
            ErrorCode.TITLE_UNKNOWN: 409,
            ErrorCode.INHERITANCE_UNRESOLVED: 409,
            ErrorCode.CALLER_IDENTITY_UNVERIFIED: 409,
            ErrorCode.CALLER_ENDPOINT_NOT_ALLOWED: 403,
            ErrorCode.CALLER_NOT_BOUND: 403,
            ErrorCode.RECEIVER_OFFLINE: 409,
            ErrorCode.TARGET_CHANGED: 409,
            ErrorCode.CAPACITY_CONFIRMATION: 409,
            ErrorCode.REQUEST_KEY_CONFLICT: 409,
            ErrorCode.MESSAGE_DISPATCH_DISABLED: 409,
            ErrorCode.MESSAGE_PENDING: 409,
            ErrorCode.ROUND_LIMIT_REACHED: 409,
            ErrorCode.TARGET_BUSY: 409,
            ErrorCode.MESSAGE_TOO_LARGE: 413,
            ErrorCode.REPLY_CURSOR_INVALID: 400,
            ErrorCode.EVIDENCE_UNAVAILABLE: 409,
        }
        return JSONResponse(
            {"code": error.code.value, "message": message(error.code.value)},
            status_code=statuses.get(error.code, 503),
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {
                "code": "invalid_input",
                "fields": [
                    {"path": list(item["loc"]), "type": item["type"]} for item in error.errors()
                ],
            },
            status_code=422,
        )

    @app.get("/")
    async def index() -> Response:
        return Response(
            files("agent_context_hub.web").joinpath("index.html").read_bytes(),
            media_type="text/html",
        )

    @app.get("/app.js")
    async def javascript() -> Response:
        return Response(
            files("agent_context_hub.web").joinpath("app.js").read_bytes(),
            media_type="text/javascript",
        )

    @app.get("/app.css")
    async def stylesheet() -> Response:
        return Response(
            files("agent_context_hub.web").joinpath("app.css").read_bytes(),
            media_type="text/css",
        )

    @app.get("/favicon.ico")
    async def favicon() -> Response:
        # Browsers request this even when the static panel has no external icon.
        return Response(status_code=204)

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {"status": "ready", "instance_id": instance_id}

    @app.post("/v1/session")
    async def session(data: SessionInput, request: Request, response: Response) -> dict[str, str]:
        if request.headers.get("origin") != origin or not _matches(data.token, token):
            raise HubError(ErrorCode.AUTHENTICATION)
        response.set_cookie(cookie, token, httponly=True, samesite="strict", path="/")
        return {"csrf": csrf}

    @app.get("/v1/session")
    async def existing_session(request: Request) -> dict[str, str]:
        if not _matches(request.cookies.get(cookie), token):
            raise HubError(ErrorCode.AUTHENTICATION)
        return {"csrf": csrf}

    @app.post("/v1/shutdown")
    async def shutdown(request: Request) -> dict[str, bool]:
        authorize(request)
        if on_shutdown is None:
            raise HubError(ErrorCode.SERVICE_UNAVAILABLE)
        on_shutdown()
        return {"stopping": True}

    @app.get("/v1/status")
    async def status(request: Request) -> dict[str, object]:
        authorize(request)
        view = await service.view()
        result = {
            "store_id": view.store_id,
            "generation": view.generation,
            "pending": sum(r.state == "pending" for r in view.requests),
            "requests": len(view.requests),
            "sync_available": False,
            "sync_controls_available": sync is not None,
            "store_directory": store_directory,
            "native_last_results": (
                {key: asdict(value) for key, value in native_flow.last_results.items()}
                if native_flow is not None
                else {}
            ),
            "capabilities": {
                "explicit_sync": sync is not None,
                "native_hooks": native_flow is not None,
                "search_pack": browsing is not None,
                "native_identity": native_identity is not None,
                "messaging_enrollment": False,
                "messaging_dispatch": session_messaging is not None,
            },
        }
        return await control_response(controls, request, "status", {}, result)

    @app.get("/v1/requests")
    async def requests(request: Request) -> list[dict[str, object]]:
        authorize(request)
        return [asdict(item) for item in (await service.view()).requests]

    @app.post("/v1/diagnostic-request")
    async def diagnostic(request: Request) -> dict[str, object]:
        authorize(request)
        return asdict(await service.request_diagnostic())

    @app.post("/v1/requests/{request_id}/decision")
    async def decide(request_id: UUID, data: DecisionInput, request: Request) -> dict[str, object]:
        # A CLI/MCP bearer token alone cannot accidentally approve a user decision.
        panel_authorize(request)
        return asdict(await service.decide(RequestId(str(request_id)), data.revision, data.choice))

    if archives is not None:
        from .archive_http import archive_routes

        archive_routes(app, archives, authorize, controls)

    if sync is not None:
        from .sync_http import sync_routes

        sync_routes(app, sync, authorize, panel_authorize, controls)
        if sync.recoveries is not None:
            from .recovery_http import recovery_routes

            recovery_routes(app, sync.recoveries, recovery, authorize, panel_authorize)

    if browsing is not None:
        from .browse_http import browse_routes

        browse_routes(app, browsing, authorize, controls)

    if inventory is not None:
        from .inventory_http import inventory_routes

        inventory_routes(app, inventory, authorize)

    if legacy is not None:
        from .legacy_http import legacy_routes

        legacy_routes(app, legacy, authorize, panel_authorize)

    if native_identity is not None:
        from .native_http import native_routes

        native_routes(app, native_identity, hook_authorize, native_flow)

    if messaging is not None and peer_verifier is not None:
        messaging_routes(
            app,
            messaging,
            peer_verifier,
            authorize,
            panel_authorize,
            mcp_authorize,
            message_tasks,
            controls,
        )

    session_message_routes(
        app,
        session_messaging,
        route_verifier,
        route_receivers,
        route_contexts,
        route_profiles or RouteProfiles(),
        authorize,
        panel_authorize,
        mcp_authorize,
        instance_id=instance_id,
    )
    from .claude_wake_http import routes as claude_wake_routes

    claude_wake_routes(app, session_messaging, route_verifier, hook_authorize)
    return app
