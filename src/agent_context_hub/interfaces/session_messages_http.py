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
from agent_context_hub.application.session_messaging import SessionMessaging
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
from agent_context_hub.infrastructure.runtime.b_state import source_command
from agent_context_hub.infrastructure.runtime.compatibility import installation_view
from agent_context_hub.infrastructure.runtime.message_contexts import (
    MessageContexts,
    cursor_decode,
    cursor_encode,
)
from agent_context_hub.infrastructure.runtime.route_caller import RouteCallerVerifier
from agent_context_hub.infrastructure.runtime.route_profiles import RouteProfiles
from agent_context_hub.infrastructure.storage.message_receivers import MessageReceivers

from .message_display import peers_view, reply_view, task_view


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CallInput(Input):
    caller: dict[str, object]
    arguments: dict[str, object]


class RevisionInput(Input):
    revision: Annotated[int, Field(ge=1)]


class ContinueInput(RevisionInput):
    additional_dispatches: Literal[12] = 12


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


def page_values(
    values: list[dict[str, object]],
    signature: object,
    cursor: str | None,
    limit: int,
) -> tuple[list[dict[str, object]], str | None]:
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
) -> None:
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
        elif error.code in ("invalid_input", "invalid_cursor", "reply_cursor_invalid"):
            status = 400
        elif error.code == "message_too_large":
            status = 413
        return JSONResponse(
            {
                "code": error.code,
                "message": error.code,
                "candidate_request_ids": list(error.candidates),
                **(
                    {"diagnostic": error.inventory_diagnostic} if error.inventory_diagnostic else {}
                ),
            },
            status_code=status,
        )

    async def sessions_page(arguments: dict[str, object]) -> dict[str, object]:
        engine = available()
        values = []
        tasks = await engine.ledger.tasks()
        sessions_by_id: dict[str, RouteSession] = {}
        directory_route = getattr(engine.guard, "directory_capability", None)
        if directory_route is not None and engine.guard is not None:
            await engine.guard.check()  # One global snapshot per directory request.
        known = getattr(engine.transport, "known_status", None)
        for session in await engine.directory.sessions():
            if arguments.get("endpoint") not in (None, session.endpoint):
                continue
            if arguments.get("project_key") not in (None, session.project_key):
                continue
            query = arguments.get("query")
            if query and str(query).casefold() not in (session.title or "").casefold():
                continue
            status = await known(session) if known is not None else session.runtime_status
            if arguments.get("runtime_status") not in (None, status):
                continue
            sessions_by_id[session.session_id] = session
            view = session.public()
            view["runtime_status"] = status
            values.append(view)
        values.sort(
            key=lambda s: (
                not str(s["runtime_status"]).startswith("running"),
                -cast(float, s["last_activity"]),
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
                {k: v for k, v in arguments.items() if k != "cursor"},
                [s["session_id"] for s in values],
            ],
            cursor,
            limit,
        )
        reported = (
            {
                str(row["session_id"]): directory_route(sessions_by_id[str(row["session_id"])])
                for row in page
            }
            if directory_route and getattr(engine.guard, "enabled", False)
            else {}
        )
        for row in page:
            session = sessions_by_id[str(row["session_id"])]
            capability = reported.get(session.session_id) or await engine.transport.capability(
                session
            )
            row["native_route"] = capability.public()
            row["wake"] = {
                **await engine.ledger.wake_view(session),
                "capability": capability.qualification,
                "may_switch_window": True,
                "method": "deep_link",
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
            try:
                current = await engine.directory.identify(str(row["session_id"]))
                if current.generation == row["runtime_generation"]:
                    row["permission_observation"] = current.public()["permission_observation"]
            except RouteError:
                row["runtime_status"] = "unknown"
        return {"sessions": page, "next_cursor": next_cursor}

    @app.get("/v2/messaging/status")
    async def status(request: Request) -> dict[str, object]:
        authorize(request)
        engine = available()
        return {
            "installed_projects": list(engine.directory.installed_projects()),
            "consent": "local_installation",
            "routing_scope": "all_local",
            "messaging_enabled": bool(engine.directory.installed_projects()),
            "requires_confirmation": False,
            "qualification_configured": {
                "codex": current_profile().codex_qualified,
                "claude": current_profile().claude_qualified,
            },
            "pending_notifications": sum(
                n.state in ("pending", "blocked") for n in await engine.ledger.notices()
            ),
            "warnings": [engine.last_error] if engine.last_error else [],
            "wake_may_switch_window": True,
            "budget_policy": {"mode": "reset_to_12", "batch": 12, "human_scope": "chain_members"},
            "human_message_scan": engine.human_observer.view()
            if engine.human_observer
            else {
                "state": "unconfigured",
                "last_scan_at": None,
                "issues": [],
            },
            "installation": installation_view(receivers.state.layout)
            if receivers
            else {
                "state": "unmanaged",
                "parts": {"service": False, "codex": False, "claude": False},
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
                "project_key": project_key,
                "runtime_status": runtime_status,
                "query": query,
                "cursor": cursor,
                "limit": limit,
            }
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
        selected = []
        for task in await engine.ledger.tasks():
            if (
                receiver_session_id not in (None, task.receiver.session_id)
                or state not in (None, task.state)
                or chain_id not in (None, task.chain_id)
                or delivery_mode not in (None, task.mode)
            ):
                continue
            selected.append(await engine.task_view(task))
        page, next_cursor = page_values(
            selected,
            [
                receiver_session_id,
                state,
                chain_id,
                delivery_mode,
                [(t["request_id"], t["revision"]) for t in selected],
            ],
            cursor,
            limit,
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
    async def continue_chain(
        chain_id: str, data: ContinueInput, request: Request
    ) -> dict[str, object]:
        panel_authorize(request)
        return await available().ledger.continue_chain(chain_id, data.revision)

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
            task = result.get("task")
            chain = task.get("origin_chain_id") if isinstance(task, dict) else None
            upgrade = engine.guard.view() if engine.guard else {}
            return task_view(
                result,
                upgrade_paused=upgrade.get("sending_paused") is True,
                upgrade_reason=upgrade.get("reason"),
                human_blocked=isinstance(chain, str) and chain in engine.human_blocked,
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
            fields = {k: v for k, v in args.items() if k != "wait_seconds"}
            try:
                value = TypeAdapter(RouteInput).validate_json(
                    json.dumps(fields), strict=True, extra="forbid"
                )
            except ValidationError, ValueError, TypeError:
                raise RouteError("invalid_input") from None
            task = await engine.dispatch(caller, value)
            return display_task(
                await engine.wait(caller, str(task["request_id"]), seconds, display=not detail)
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
        last = args.get("last_turns", 10)
        limit = args.get("limit", 20)
        if (
            cursor is not None
            and not isinstance(cursor, str)
            or type(size) is not int
            or type(last) is not int
            or type(limit) is not int
        ):
            raise RouteError("invalid_input")
        query = args.get("query") if tool == "search_context" else None
        if query is not None and not isinstance(query, str):
            raise RouteError("invalid_input")
        return await contexts.read(
            caller,
            str(args.get("session_id", "")),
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
