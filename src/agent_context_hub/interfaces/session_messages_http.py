"""Local session routing and receipt diagnostics."""

import json
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated, Literal, cast

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from agent_context_hub.adapters.route_envelope import canonical, digest
from agent_context_hub.application.archives import ArchiveService
from agent_context_hub.application.message_route_ports import TaskKeys, TaskPageSelector
from agent_context_hub.application.session_messaging import SessionMessaging
from agent_context_hub.domain.endpoints import MANAGED_PARTS, MESSAGE_ENDPOINTS
from agent_context_hub.domain.endpoints import EndpointCapability as Cap
from agent_context_hub.domain.errors import HubError
from agent_context_hub.domain.message_routes import (
    RECEIVER_CLAIM_SECONDS,
    ReceiverLeaseV2,
    ReplyNotice,
    RouteError,
    RouteInput,
    RouteSession,
)
from agent_context_hub.domain.messaging import native_uuid
from agent_context_hub.endpoints.registry import EndpointRegistry, builtins
from agent_context_hub.infrastructure.runtime.b_state import source_command
from agent_context_hub.infrastructure.runtime.compatibility import installation_view
from agent_context_hub.infrastructure.runtime.context_directory import record_source_rows
from agent_context_hub.infrastructure.runtime.message_contexts import (
    MessageContexts,
    cursor_decode,
    cursor_encode,
)
from agent_context_hub.infrastructure.runtime.route_caller import RouteCallerVerifier
from agent_context_hub.infrastructure.runtime.route_profiles import RouteProfiles
from agent_context_hub.infrastructure.runtime.source_inspection import (
    inspect_snapshot,
    inspect_source,
)
from agent_context_hub.infrastructure.storage.message_receivers import MessageReceivers

from .message_display import peers_view, reply_view, task_view


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CallInput(Input):
    caller: dict[str, object]
    arguments: dict[str, object]


class Exchange(Input):
    scope: str = ""
    report: dict[str, object]


class RevisionInput(Input):
    revision: Annotated[int, Field(ge=1)]


class PresenceInput(Input):
    boot_id: str
    desktop_id: str
    native_id: str
    registry_version: str
    lease_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    socket_matches: Literal[True]
    credential_present: Literal[True]


class ReceiverInput(PresenceInput):
    pass


class ResultInput(ReceiverInput):
    item_id: str
    permit_id: str
    notification: bool = False
    state: Literal["not_sent", "write_unconfirmed", "unknown"]
    reason: Annotated[str, Field(pattern=r"^[a-z0-9_]{1,100}$")] | None = None


def page_values[T](
    values: list[T],
    signature: object,
    cursor: str | None,
    limit: int,
) -> tuple[list[T], str | None]:
    stamp = digest(canonical(signature).encode())
    start = 0
    if cursor:
        data = cursor_decode(cursor)
        if data.get("signature") != stamp or type(data.get("start")) is not int:
            raise RouteError("cursor_snapshot_changed")
        start = cast(int, data["start"])
        if not 0 <= start <= len(values):
            raise RouteError("invalid_cursor")
    end = min(start + limit, len(values))
    return values[start:end], cursor_encode({"signature": stamp, "start": end}) if end < len(
        values
    ) else None


def session_scope(service: SessionMessaging | None) -> dict[str, dict[str, object]]:
    """Report the scope loaded by this Hub without disclosing IDs or chat titles."""
    if service is None:
        return {}
    extension = getattr(service.transport, "extension", None)
    scopes: dict[str, dict[str, object]] = {}
    for name, profile in MESSAGE_ENDPOINTS.items():
        if profile.transport == "sidecar":
            keys = extension.provider.enabled if extension and extension.name == name else ()
            if keys == "all_local":
                scopes[name] = {"mode": "local_discovery"}
            elif keys:
                scopes[name] = {"mode": "registered_ids", "registered_count": len(keys)}
            else:
                scopes[name] = {"mode": "disabled"}
        else:
            scopes[name] = {"mode": "local_discovery"}
    return scopes


def session_message_routes(
    app: FastAPI,
    service: SessionMessaging | None,
    verifier: RouteCallerVerifier | None,
    receivers: MessageReceivers | None,
    contexts: MessageContexts | None,
    profiles: RouteProfiles,
    authorize: Callable[[Request], None],
    panel_authorize: Callable[[Request], None],
    mcp_authorize: Callable[[Request], None],
    instance_id: str = "",
    store_directory: str | None = None,
    archives: ArchiveService | None = None,
    endpoint_registry: EndpointRegistry | None = None,
) -> None:
    registry = endpoint_registry or (contexts.registry if contexts is not None else builtins())

    def current_profile(session: RouteSession | None = None) -> RouteProfiles:
        holder = getattr(service.guard, "profile", None) if service else None
        return holder(session) if holder else profiles

    def available() -> SessionMessaging:
        if service is None:
            raise RouteError("service_unavailable")
        return service

    @app.exception_handler(RouteError)
    async def route_error(_: Request, error: RouteError) -> JSONResponse:
        status = 409
        if error.code in ("service_unavailable", "session_inventory_unavailable"):
            status = 503
        elif error.code in ("not_found", "target_not_found"):
            status = 404
        elif error.code in (
            "receipt_not_owned",
            "outside_installed_project",
            "messaging_not_enabled",
            "receiver_lease_unverified",
        ):
            status = 403
        elif error.code in (
            "invalid_input", "invalid_cursor", "reply_cursor_invalid", "page_too_small",
        ):
            status = 400
        elif error.code == "message_too_large":
            status = 413
        return JSONResponse(
            {
                "code": error.code,
                "message": error.code,
                "candidate_request_ids": list(error.candidates),
                **error.public_details(),
            },
            status_code=status,
        )

    async def sessions_page(arguments: dict[str, object]) -> dict[str, object]:
        engine = service
        purpose = arguments.get("purpose", "send")
        endpoint = arguments.get("endpoint")
        query = arguments.get("query")
        if (
            purpose not in ("send", "read")
            or (endpoint is not None
                and (not isinstance(endpoint, str) or registry.find(endpoint) is None))
            or query is not None and not isinstance(query, str)
        ):
            raise RouteError("invalid_input")
        reading = purpose == "read"
        if engine is None and not reading:
            raise RouteError("service_unavailable")
        values: list[dict[str, object]] = []
        sessions_by_id: dict[str, RouteSession] = {}
        session_endpoints = [
            entry.description.name for entry in registry.entries
            if endpoint in (None, entry.description.name)
            and (entry.description.supports(Cap.ACCEPT_TASKS)
                 or (reading and entry.file_format is not None))
        ]
        unavailable: list[dict[str, str]] = []
        directory_route = getattr(engine.guard, "directory_capability", None) if engine else None
        if (
            session_endpoints
            and directory_route is not None
            and engine
            and engine.guard is not None
        ):
            await engine.guard.check()
        known = getattr(engine.transport, "known_status", None) if engine else None
        native_sessions: tuple[RouteSession, ...] = ()
        if session_endpoints:
            try:
                if engine is None:
                    raise RouteError("session_inventory_unavailable")
                native_sessions = await engine.directory.sessions()
            except RouteError as error:
                if not reading or error.code != "session_inventory_unavailable":
                    raise
                unavailable.extend(
                    # Record-backed providers have an independent read path below.
                    {"endpoint": entry.description.name, "code": error.code}
                    for entry in registry.entries
                    if entry.description.name in session_endpoints and entry.file_format is not None
                )
        for session in native_sessions:
            entry = registry.find(session.endpoint)
            if entry is None or not entry.description.supports(
                Cap.CONTEXT_READ if reading else Cap.ACCEPT_TASKS
            ):
                continue
            if endpoint not in (None, session.endpoint):
                continue
            if arguments.get("project_key") not in (None, session.project_key):
                continue
            if query and query.casefold() not in (session.title or "").casefold():
                continue
            status = await known(session) if known is not None else session.runtime_status
            if arguments.get("runtime_status") not in (None, status):
                continue
            sessions_by_id[session.session_id] = session
            view = session.public()
            view["runtime_status"] = status
            if reading:
                view.update(kind="message_session", readable=True,
                            sendable=entry.description.supports(Cap.ACCEPT_TASKS))
            values.append(view)
        if (reading and arguments.get("project_key") is None
                and arguments.get("runtime_status") is None):
            sources, failed = await record_source_rows(registry, endpoint, query)
            values.extend(s for s in sources if s["session_id"] not in sessions_by_id)
            unavailable.extend(failed)
        values.sort(
            key=lambda s: (
                s.get("kind") == "read_only_source",
                not str(s["runtime_status"]).startswith("running"),
                (-cast(float, s["last_activity"])
                 if s["last_activity"] is not None else float("inf")),
                str(s["session_id"]),
            )
        )
        limit = arguments.get("limit", 20)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise RouteError("invalid_input")
        cursor = arguments.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise RouteError("invalid_cursor")
        page, next_cursor = page_values(
            values,
            [
                {k: v for k, v in arguments.items()
                 if k != "cursor" and (reading or k != "purpose")},
                [s["session_id"] for s in values],
            ],
            cursor,
            limit,
        )
        tasks = (
            await engine.ledger.tasks(active=True)
            if engine and any(str(row["session_id"]) in sessions_by_id for row in page) else ()
        )
        reported = (
            {
                str(row["session_id"]): directory_route(sessions_by_id[str(row["session_id"])])
                for row in page if str(row["session_id"]) in sessions_by_id
            }
            if engine and directory_route and getattr(engine.guard, "enabled", False)
            else {}
        )
        for row in page:
            row_id = str(row["session_id"])
            if engine is None or row_id not in sessions_by_id:
                continue
            session = sessions_by_id[row_id]
            capability = reported.get(session.session_id) or await engine.transport.capability(
                session
            )
            row["native_route"] = capability.public()
            registered = registry.find(session.endpoint)
            if registered and registered.description.supports(Cap.WAKE) and capability.wake:
                row["wake"] = {
                    **await engine.ledger.wake_view(session),
                    "capability": capability.qualification,
                    "may_switch_window": True,
                    "method": "deep_link",
                }
            else:
                # An online receiver can process an idle chat without launching the app.
                row["wake"] = {
                    "state": "unavailable",
                    "capability": "unavailable",
                    "may_switch_window": False,
                    "method": None,
                }
            row["delivery_modes"] = {"queue": capability.queue, "insert": capability.insert}
            own = [t for t in tasks if t.receiver.session_id == session.session_id]
            row["queue_summary"] = {
                "waiting": sum(
                    t.permit_id is None
                    and t.state in ("queued", "waking", "blocked", "budget_paused")
                    for t in own
                ),
                "awaiting_reply": sum(
                    t.state in ("delivering", "delivered", "awaiting_reply") for t in own
                ),
                "blocked": sum(t.state in ("unknown", "blocked", "budget_paused") for t in own),
            }
            # Only file-backed clients have a separate permission observation.
            # Reopening a live sidecar index once per row can mix generations.
            if registered and registered.record_provider is not None:
                continue
            try:
                current = await engine.directory.identify(str(row["session_id"]))
                if current.generation == row["runtime_generation"]:
                    row["permission_observation"] = current.public()["permission_observation"]
            except RouteError:
                row["runtime_status"] = "unknown"
        return {"sessions": page, "next_cursor": next_cursor,
                **({"unavailable_endpoints": unavailable} if reading else {})}

    @app.post("/v2/messaging/sidecar/exchange")
    async def sidecar(data: Exchange, request: Request) -> dict[str, object]:
        mcp_authorize(request)
        engine = available()
        extension = getattr(engine.transport, "extension", None)
        if extension is None or request.client is None or engine.guard is None:
            raise RouteError("receiver_identity_unverified")
        authorized = getattr(engine.guard, "enabled", False) and await engine.guard.check()
        response: dict[str, object] = await extension.exchange(
            request.client.port, data.report, authorized, data.scope
        )
        return response

    @app.get("/v2/messaging/status")
    async def status(request: Request) -> dict[str, object]:
        authorize(request)
        engine = available()
        return {
            "endpoints": registry.catalog(),
            "installed_projects": list(engine.directory.installed_projects()),
            "consent": "local_installation",
            "routing_scope": "all_local",
            "session_scope": session_scope(engine),
            "messaging_enabled": bool(engine.directory.installed_projects()),
            "requires_confirmation": False,
            "qualification_configured": {
                "codex": current_profile().codex_qualified
                or getattr(engine.transport, "relay", None) is not None,
                "claude": current_profile().claude_qualified,
                "antigravity": getattr(engine.transport, "extension", None) is not None,
            },
            "pending_notifications": sum(
                n.state in ("pending", "blocked") and engine.supports_notice(n.recipient)
                for n in await engine.ledger.notices(active=True)
            ),
            "warnings": [engine.last_error] if engine.last_error else [],
            "wake_may_switch_window": True,
            "budget_policy": {"mode": "unlimited"},
            "human_message_scan": engine.human_scan_status(),
            "installation": installation_view(receivers.state.layout)
            if receivers
            else {
                "state": "unmanaged",
                "parts": dict.fromkeys(MANAGED_PARTS, False),
            },
            "service": {
                "state": "running",
                "instance_id": instance_id,
            },
            "upgrade": engine.guard.view()
            if engine.guard
            else {
                "state": "unconfigured",
                "sending_paused": True,
                "reason": None,
                "event_id": None,
                "observed_at": None,
                "summary": "尚未配置正式资格。",
                "recheck_command": source_command(
                    *(("--store", store_directory) if store_directory else ()),
                    "upgrade",
                    "inspect",
                    "--json",
                ),
                "baseline": [],
                "current": [],
            },
        }

    @app.get("/v2/messaging/sessions")
    async def sessions(
        request: Request,
        endpoint: str | None = None,
        purpose: Literal["send", "read"] = "send",
        project_key: str | None = None,
        runtime_status: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> dict[str, object]:
        authorize(request)
        return await sessions_page(
            {
                "endpoint": endpoint,
                "purpose": purpose,
                "project_key": project_key,
                "runtime_status": runtime_status,
                "query": query,
                "cursor": cursor,
                "limit": limit,
            }
        )

    @app.get("/v2/messaging/source-inspection")
    async def source_inspection(
        request: Request, endpoint: str | None = None, source_id: str | None = None,
        snapshot_id: str | None = None,
    ) -> dict[str, object]:
        authorize(request)
        archive = archives or (contexts.archives if contexts is not None else None)
        if archive is None:
            raise RouteError("service_unavailable")
        if snapshot_id is not None and endpoint is None and source_id is None:
            return await inspect_snapshot(archive, snapshot_id)
        if endpoint is None or not source_id or snapshot_id is not None:
            raise RouteError("invalid_input")
        return await inspect_source(
            archive, service.directory if service is not None else None,
            registry, endpoint, source_id,
        )

    @app.get("/v2/messaging/tasks")
    async def tasks(
        request: Request,
        receiver_session_id: str | None = None,
        state: str | None = None,
        chain_id: str | None = None,
        delivery_mode: str | None = None,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> dict[str, object]:
        authorize(request)
        engine = available()

        def select(keys: TaskKeys) -> tuple[TaskKeys, str | None]:
            signature = [receiver_session_id, state, chain_id, delivery_mode, keys]
            return page_values(keys, signature, cursor, limit)

        page, next_cursor = await engine.task_views(
            TaskPageSelector(select, receiver_session_id, state, chain_id, delivery_mode)
        )
        grouped: dict[str, list[dict[str, object]]] = {}
        for item in page:
            receiver = item["receiver"]
            assert isinstance(receiver, dict)
            grouped.setdefault(str(receiver["session_id"]), []).append(item)
        return {
            "receiver_queues": [
                {"receiver_session_id": key, "tasks": value} for key, value in grouped.items()
            ],
            "next_cursor": next_cursor,
        }

    @app.get("/v2/messaging/chains")
    async def chains(request: Request) -> dict[str, object]:
        authorize(request)
        return {"chains": list(await available().ledger.chains())}

    @app.post("/v2/messaging/chains/{chain_id}/continue")
    async def continue_chain(chain_id: str, request: Request) -> JSONResponse:
        panel_authorize(request)
        return JSONResponse({"code": "retired_api", "replacement": None}, status_code=410)

    @app.post("/v2/messaging/tasks/{request_id}/{action}")
    async def task_action(
        request_id: str, action: Literal["cancel", "abandon"], data: RevisionInput, request: Request
    ) -> dict[str, object]:
        panel_authorize(request)
        engine = available()
        return await engine.task_view(await engine.ledger.action(request_id, data.revision, action))

    @app.get("/v2/messaging/replies/{reply_group_id}")
    async def reply(
        reply_group_id: str,
        request: Request,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=16384)] = 16384,
    ) -> dict[str, object]:
        authorize(request)
        engine = available()
        group = await engine.ledger.reply(reply_group_id)
        return engine.codec.reply_page(group, group.members[0], cursor, limit)

    @app.post("/v2/messaging/mcp/{tool}")
    async def mcp_call(tool: str, data: CallInput, request: Request) -> dict[str, object]:
        mcp_authorize(request)
        engine = available()
        if verifier is None or request.client is None:
            raise RouteError("caller_identity_unverified")
        allowed = {
            "list_message_peers",
            "dispatch_task",
            "abandon_task",
            "await_reply",
            "read_reply",
            "read_context",
            "search_context",
        }
        if tool not in allowed:
            raise RouteError("not_found")
        caller = await verifier.caller(
            request.client.port,
            data.caller,
            tool,
            data.arguments,
            require_origin=tool == "dispatch_task",
        )
        detail = data.arguments.get("detail", False)
        if type(detail) is not bool:
            raise RouteError("invalid_input")
        args = {k: v for k, v in data.arguments.items() if k != "detail"}

        def display_task(result: dict[str, object]) -> dict[str, object]:
            if detail:
                return result
            upgrade = engine.guard.view() if engine.guard else {}
            return task_view(
                result,
                upgrade_paused=upgrade.get("sending_paused") is True,
                upgrade_reason=upgrade.get("reason"),
            )

        if tool == "list_message_peers":
            result = await sessions_page(args)
            return result if detail else peers_view(result)
        if tool == "abandon_task":
            rid = args.get("request_id")
            if set(args) != {"request_id"} or not isinstance(rid, str) or not native_uuid(rid):
                raise RouteError("invalid_input")
            return display_task({"task": await engine.abandon(caller, rid)})
        if tool == "dispatch_task":
            seconds = args.get("wait_seconds", 0)
            if type(seconds) is not int or not 0 <= seconds <= 40:
                raise RouteError("invalid_input")
            target_id = args.get("target_session_id")
            if isinstance(target_id, str):
                target, separator, _ = target_id.partition(":")
                entry = registry.find(target) if separator else None
                if entry is not None and not entry.description.supports(Cap.ACCEPT_TASKS):
                    raise RouteError("endpoint_capability_missing")
            fields = {k: v for k, v in args.items() if k != "wait_seconds"}
            try:
                value = TypeAdapter(RouteInput).validate_json(
                    json.dumps(fields), strict=True, extra="forbid"
                )
            except ValidationError, ValueError, TypeError:
                raise RouteError("invalid_input") from None
            task = await engine.admit(caller, value)
            return display_task(
                await engine.wait(caller, task.request_id, seconds, display=not detail)
            )
        if tool == "await_reply":
            seconds = args.get("seconds", 40)
            if type(seconds) is not int:
                raise RouteError("invalid_input")
            return display_task(
                await engine.wait(
                    caller, str(args.get("request_id", "")), seconds, display=not detail
                )
            )
        if tool == "read_reply":
            size = args.get("limit", 16384)
            cursor = args.get("cursor")
            if type(size) is not int or cursor is not None and not isinstance(cursor, str):
                raise RouteError("invalid_input")
            result = await engine.read_reply(
                caller, str(args.get("request_id", "")), cursor, size, display=not detail
            )
            return result if detail else reply_view(result)
        if contexts is None:
            raise RouteError("service_unavailable")
        cursor = args.get("cursor")
        size = args.get("max_bytes", 16384)
        last = args.get("last_turns")
        limit = args.get("limit", 20)
        if (
            cursor is not None
            and not isinstance(cursor, str)
            or type(size) is not int
            or last is not None and type(last) is not int
            or type(limit) is not int
        ):
            raise RouteError("invalid_input")
        query = args.get("query") if tool == "search_context" else None
        session_id = args.get("session_id")
        if (not isinstance(session_id, str)
            or query is not None and not isinstance(query, str)
            or tool == "search_context" and not query):
            raise RouteError("invalid_input")
        return await contexts.read(
            caller,
            session_id,
            cursor=cursor,
            max_bytes=size,
            last_turns=last,
            limit=limit,
            query=query,
        )

    async def authenticated_receiver(request: Request, body: dict[str, object]) -> ReceiverLeaseV2:
        mcp_authorize(request)
        if verifier is None or receivers is None or request.client is None:
            raise RouteError("receiver_identity_unverified")
        fresh = await verifier.presence(request.client.port, body)
        old = await receivers.authenticate(
            fresh.session.session_id,
            fresh.boot_id,
            request.headers.get("x-ach-receiver-token", ""),
            time.time(),
        )
        if (old.process_generation, old.session.generation) != (
            fresh.process_generation,
            fresh.session.generation,
        ):
            raise RouteError("receiver_identity_unverified")
        await receivers.put(fresh)
        return fresh

    @app.post("/v2/messaging/receiver/presence")
    async def presence(data: PresenceInput, request: Request) -> dict[str, object]:
        mcp_authorize(request)
        engine = available()
        if verifier is None or receivers is None or request.client is None:
            raise RouteError("receiver_identity_unverified")
        try:
            lease = await verifier.presence(request.client.port, data.model_dump())
        except (RouteError, HubError) as error:
            if error.code != "messaging_not_enabled":
                await receivers.diagnostics.record(data.desktop_id, error)
                raise
            return {
                "state": "messaging_not_enabled",
                "instance_id": receivers.instance_id,
                "sending_enabled": False,
                "retry_after": 60,
            }
        await receivers.put(lease)
        capability = await engine.transport.capability(lease.session)
        offer = getattr(engine.guard, "offer", None)
        profile = offer(lease) if offer else profiles
        return {
            "state": "online",
            "instance_id": lease.instance_id,
            "sending_enabled": capability.qualification == "verified"
            and (engine.guard is None or await engine.guard.check()),
            "profile": asdict(profile),
        }

    @app.post("/v2/messaging/receiver/claim")
    async def claim(data: ReceiverInput, request: Request) -> dict[str, object]:
        deadline = time.monotonic() + RECEIVER_CLAIM_SECONDS  # Client HTTP timeout is 3s.
        lease = await authenticated_receiver(request, data.model_dump())
        engine = available()
        offered = getattr(engine.guard, "offered_profile", None)
        if offered is not None and offered(lease) is None:
            return {"claim": None, "notification": False, "reason": "receiver_profile_stale"}
        item = await engine.claim_receiver(
            lease.session,
            lease.boot_id,
            deadline=deadline,
            disconnected=request.is_disconnected,
            still_offered=(lambda: offered(lease) is not None) if offered else None,
        )
        return {
            "claim": asdict(item) if item else None,
            "notification": isinstance(item, ReplyNotice),
            "reason": "receiver_profile_stale"
            if item is None and offered and offered(lease) is None
            else "receiver_claim_expired"
            if item is None and time.monotonic() >= deadline
            else None,
        }

    @app.post("/v2/messaging/receiver/result")
    async def receiver_result(data: ResultInput, request: Request) -> dict[str, object]:
        body = data.model_dump(exclude={"item_id", "permit_id", "notification", "state", "reason"})
        lease = await authenticated_receiver(request, body)
        await available().receiver_result(
            lease.session,
            lease.boot_id,
            data.item_id,
            data.permit_id,
            data.state,
            data.reason,
            notification=data.notification,
        )
        return {"state": "recorded"}
