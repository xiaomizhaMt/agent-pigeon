"""B enrollment API. Decisions require the existing browser-only authorization."""

import json
from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated, Literal, Protocol

from fastapi import FastAPI, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_context_hub.application.controls import ControlService
from agent_context_hub.application.messaging import MessagingService
from agent_context_hub.application.messaging_peers import MessagingPeers
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.message_tasks import (
    DispatchInput,
    ReceiverReadiness,
    TaskReference,
    WorkerResult,
)
from agent_context_hub.domain.messaging import CodexCaller, MessageState, ReplyCursor
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot

from .control_response import control_response

UUIDText = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")]


class PeerVerifier(Protocol):
    async def codex(self, client_port: int) -> None: ...
    async def receiver(
        self,
        client_port: int,
        boot_id: str,
        desktop_id: str,
        native_id: str,
        registry_version: str,
        now: float,
    ) -> ReceiverSnapshot: ...
    async def readiness(
        self,
        client_port: int,
        boot_id: str,
        desktop_id: str,
        native_id: str,
        registry_version: str,
        now: float,
    ) -> ReceiverReadiness: ...


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CallerInput(Input):
    thread_id: UUIDText
    turn_id: UUIDText


class PresenceInput(Input):
    boot_id: UUIDText
    desktop_id: Annotated[
        str, Field(pattern=r"^local_[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
    ]
    native_id: UUIDText
    registry_version: Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$", max_length=80)]
    lease_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    socket_matches: Literal[True]
    credential_present: Literal[True]


class JoinInput(Input):
    candidate_id: UUIDText


class BindingInput(Input):
    codex_member_id: UUIDText
    claude_member_id: UUIDText


class RevokeInput(Input):
    revision: Annotated[int, Field(ge=1)]


class ReferenceInput(Input):
    kind: Literal["archive", "receipt"]
    reference_id: Annotated[str, Field(min_length=1, max_length=512)]
    start: Annotated[int, Field(ge=0)]
    length: Annotated[int, Field(ge=1)]


class DispatchTaskInput(CallerInput):
    wait_seconds: Annotated[int, Field(ge=0, le=40)] = 0
    binding_id: UUIDText
    request_key: Annotated[str, Field(min_length=1, max_length=128)]
    task_body: Annotated[str, Field(min_length=1, max_length=4096)]
    context_refs: Annotated[list[ReferenceInput], Field(max_length=16)] = Field(
        default_factory=list
    )


class WaitInput(CallerInput):
    seconds: Annotated[int, Field(ge=0, le=40)] = 40


class CursorInput(Input):
    request_id: UUIDText
    reply_message_id: Annotated[str, Field(min_length=1, max_length=512)]
    reply_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    next_byte: Annotated[int, Field(ge=0)]


class PageInput(CallerInput):
    cursor: CursorInput | None = None
    limit: Annotated[int, Field(ge=1, le=16384)] = 16384


class ReceiverInput(Input):
    boot_id: UUIDText
    desktop_id: Annotated[
        str, Field(pattern=r"^local_[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
    ]
    native_id: UUIDText
    registry_version: Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$", max_length=80)]
    binding_id: UUIDText
    lease_id: UUIDText
    service_instance_id: UUIDText


class ClaimInput(ReceiverInput):
    claim_id: UUIDText


class ResultInput(ClaimInput):
    state: Literal["not_sent", "write_unconfirmed", "unknown_after_claim"]
    reason: Annotated[str, Field(min_length=1, max_length=80)]


def messaging_routes(
    app: FastAPI,
    peers: MessagingPeers,
    verifier: PeerVerifier,
    authorize: Callable[[Request], None],
    panel_authorize: Callable[[Request], None],
    mcp_authorize: Callable[[Request], None],
    tasks: MessagingService | None = None,
    controls: ControlService | None = None,
) -> None:
    def client_port(request: Request) -> int:
        if request.client is None or request.client.host != "127.0.0.1":
            raise HubError(ErrorCode.AUTHENTICATION)
        return request.client.port

    @app.post("/v1/messaging/codex/offer")
    async def offer(data: CallerInput, request: Request) -> dict[str, object]:
        mcp_authorize(request)
        await verifier.codex(client_port(request))
        candidate = await peers.offer_codex(CodexCaller(data.thread_id, data.turn_id))
        return {
            "candidate_id": candidate.candidate_id,
            "state": "awaiting_panel",
            "peer": asdict(candidate.peer),
            "dispatch_available": tasks is not None and tasks.dispatch_enabled,
        }

    @app.post("/v1/messaging/receiver/presence")
    async def presence(data: PresenceInput, request: Request) -> dict[str, object]:
        mcp_authorize(request)
        observed = await verifier.receiver(
            client_port(request),
            data.boot_id,
            data.desktop_id,
            data.native_id,
            data.registry_version,
            peers.clock.now(),
        )
        candidate, leases = await peers.receiver_seen(observed, data.lease_sha256)
        return {
            "candidate_id": candidate.candidate_id,
            "instance_id": peers.instance_id,
            "dispatch_available": tasks is not None and tasks.dispatch_enabled,
            # Return no raw credential, token hash, or native socket to any endpoint.
            "leases": [
                {
                    "lease_id": v.lease_id,
                    "binding_id": v.binding_id,
                    "binding_revision": v.binding_revision,
                    "expires_at": v.expires_at,
                }
                for v in leases
            ],
        }

    @app.get("/v1/messaging/peers")
    async def status(request: Request) -> dict[str, object]:
        authorize(request)
        candidates, members, bindings = await peers.snapshot()
        now = peers.clock.now()
        by_key = {m.peer.key: m for m in members}
        items = []
        for candidate in candidates:
            member = by_key.get(candidate.peer.key)
            state = (
                ("offline" if candidate.receiver else "offer_expired")
                if not candidate.fresh(now)
                else "joined"
                if member and member.accepts(candidate)
                else "confirmation_required"
            )
            items.append(
                {
                    **asdict(candidate),
                    "state": state,
                    "member_id": member.member_id if member else None,
                }
            )
        return {
            "instance_id": peers.instance_id,
            "observed_at": now,
            "candidates": items,
            "members": [asdict(v) for v in members],
            "bindings": [asdict(v) for v in bindings],
            "dispatch_available": tasks is not None and tasks.dispatch_enabled,
        }

    @app.post("/v1/messaging/joins/preview")
    async def join_preview(data: JoinInput, request: Request) -> dict[str, object]:
        panel_authorize(request)
        return asdict(await peers.join_preview(data.candidate_id))

    @app.post("/v1/messaging/joins/{preview_id}/confirm")
    async def join_confirm(preview_id: str, request: Request) -> dict[str, object]:
        panel_authorize(request)
        return asdict(await peers.confirm_join(preview_id))

    @app.post("/v1/messaging/members/{member_id}/revoke")
    async def member_revoke(
        member_id: str, data: RevokeInput, request: Request
    ) -> dict[str, object]:
        panel_authorize(request)
        return asdict(await peers.revoke_member(member_id, data.revision))

    @app.post("/v1/messaging/bindings/preview")
    async def binding_preview(data: BindingInput, request: Request) -> dict[str, object]:
        panel_authorize(request)
        return asdict(await peers.binding_preview(data.codex_member_id, data.claude_member_id))

    @app.post("/v1/messaging/bindings/{preview_id}/confirm")
    async def binding_confirm(preview_id: str, request: Request) -> dict[str, object]:
        panel_authorize(request)
        return asdict(await peers.confirm_binding(preview_id))

    @app.post("/v1/messaging/bindings/{binding_id}/revoke")
    async def binding_revoke(
        binding_id: str, data: RevokeInput, request: Request
    ) -> dict[str, object]:
        panel_authorize(request)
        return asdict(await peers.revoke_binding(binding_id, data.revision))

    if tasks is not None:
        task_routes(
            app, tasks, verifier, authorize, panel_authorize, mcp_authorize, client_port, controls
        )


def task_routes(
    app: FastAPI,
    tasks: MessagingService,
    verifier: PeerVerifier,
    authorize: Callable[[Request], None],
    panel_authorize: Callable[[Request], None],
    mcp_authorize: Callable[[Request], None],
    client_port: Callable[[Request], int],
    controls: ControlService | None = None,
) -> None:
    async def caller(data: CallerInput, request: Request) -> CodexCaller:
        mcp_authorize(request)
        await verifier.codex(client_port(request))
        return CodexCaller(data.thread_id, data.turn_id)

    async def returned(
        request: Request,
        operation: str,
        arguments: dict[str, object],
        who: CodexCaller,
        result: dict[str, object],
    ) -> dict[str, object]:
        value = {**result, "_ach_caller": asdict(who), "validation_scope": tasks.validation_scope}
        return await control_response(controls, request, operation, arguments, value)

    async def first_page(who: CodexCaller, value: dict[str, object]) -> dict[str, object]:
        receipt_value = value["receipt"]
        assert isinstance(receipt_value, dict)
        page = None
        if receipt_value["state"] == MessageState.REPLY_RECEIVED:
            page = asdict(await tasks.read_reply(who, str(receipt_value["request_id"])))
        return {**value, "reply_page": page}

    @app.post("/v1/messaging/peers/for-caller")
    async def peers_for_caller(data: CallerInput, request: Request) -> dict[str, object]:
        who = await caller(data, request)
        candidates, members, bindings = await tasks.peers.snapshot()
        found = []
        for binding in bindings:
            if not binding.enabled or binding.codex_thread_id != who.thread_id:
                continue
            member = next(
                (m for m in members if m.enabled and m.peer.actor_id == binding.claude_desktop_id),
                None,
            )
            candidate = next(
                (c for c in candidates if c.peer.actor_id == binding.claude_desktop_id), None
            )
            found.append(
                {
                    "binding": asdict(binding),
                    "receiver": asdict(member.peer) if member else None,
                    "receiver_online": bool(
                        member
                        and candidate
                        and member.accepts(candidate)
                        and candidate.fresh(tasks.peers.clock.now())
                    ),
                    "permission": asdict(candidate.receiver.permission)
                    if candidate and candidate.receiver
                    else None,
                }
            )
        return await returned(
            request,
            "list_message_peers",
            {},
            who,
            {"peers": found, "dispatch_available": tasks.dispatch_enabled},
        )

    def secret(request: Request) -> bytes:
        try:
            value = request.headers.get("x-ach-receiver-token", "")
            if len(value) != 64:
                raise ValueError("lease")
            raw = bytes.fromhex(value)
            if len(raw) != 32:
                raise ValueError("lease")
            return raw
        except ValueError:
            raise HubError(ErrorCode.AUTHENTICATION) from None

    async def ready(data: ReceiverInput, request: Request) -> ReceiverReadiness:
        mcp_authorize(request)
        secret(request)  # Reject shared-token-only calls before OS/source work.
        return await verifier.readiness(
            client_port(request),
            data.boot_id,
            data.desktop_id,
            data.native_id,
            data.registry_version,
            tasks.peers.clock.now(),
        )

    @app.post("/v1/messaging/tasks/dispatch")
    async def dispatch(data: DispatchTaskInput, request: Request) -> dict[str, object]:
        who = await caller(data, request)
        value = DispatchInput(
            data.binding_id,
            data.request_key,
            data.task_body,
            tuple(TaskReference(**r.model_dump()) for r in data.context_refs),
        )
        outcome = await tasks.dispatch(who, value)
        if data.wait_seconds and outcome.receipt.state.holds_receiver_slot:
            outcome = await tasks.await_reply(who, outcome.receipt.request_id, data.wait_seconds)
        arguments = {
            "binding_id": data.binding_id,
            "request_key": data.request_key,
            "task_body": data.task_body,
            "context_refs": [r.model_dump() for r in data.context_refs],
            "wait_seconds": data.wait_seconds,
        }
        return await returned(
            request, "dispatch_task", arguments, who, await first_page(who, asdict(outcome))
        )

    @app.post("/v1/messaging/tasks/{request_id}/receipt")
    async def receipt(request_id: str, data: CallerInput, request: Request) -> dict[str, object]:
        return asdict(await tasks.receipt(await caller(data, request), request_id))

    @app.get("/v1/messaging/tasks/{request_id}/receipt")
    async def historical_receipt(request_id: str, request: Request) -> dict[str, object]:
        authorize(request)
        return asdict(await tasks.historical_receipt(request_id))

    @app.get("/v1/messaging/tasks/{request_id}/reply")
    async def historical_reply(
        request_id: str,
        request: Request,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=16384)] = 16384,
    ) -> dict[str, object]:
        authorize(request)
        try:
            parsed = CursorInput.model_validate(json.loads(cursor)) if cursor else None
        except ValueError, TypeError, ValidationError:
            raise HubError(ErrorCode.INVALID_INPUT) from None
        page_cursor = ReplyCursor(**parsed.model_dump()) if parsed else None
        return asdict(await tasks.historical_reply(request_id, page_cursor, limit))

    @app.post("/v1/messaging/tasks/{request_id}/await")
    async def wait(request_id: str, data: WaitInput, request: Request) -> dict[str, object]:
        who = await caller(data, request)
        outcome = await tasks.await_reply(who, request_id, data.seconds)
        return await returned(
            request,
            "await_reply",
            {"request_id": request_id, "seconds": data.seconds},
            who,
            await first_page(who, asdict(outcome)),
        )

    @app.post("/v1/messaging/tasks/{request_id}/reply")
    async def reply(request_id: str, data: PageInput, request: Request) -> dict[str, object]:
        cursor = ReplyCursor(**data.cursor.model_dump()) if data.cursor else None
        who = await caller(data, request)
        value = asdict(await tasks.read_reply(who, request_id, cursor, data.limit))
        return {**value, "_ach_caller": asdict(who), "validation_scope": tasks.validation_scope}

    @app.get("/v1/messaging/tasks")
    async def pending(request: Request) -> dict[str, object]:
        authorize(request)
        return {"pending": [asdict(v) for v in await tasks.pending()]}

    @app.post("/v1/messaging/tasks/{request_id}/abandon")
    async def abandon(request_id: str, data: RevokeInput, request: Request) -> dict[str, object]:
        panel_authorize(request)
        return asdict(await tasks.abandon(request_id, data.revision))

    @app.post("/v1/messaging/receiver/claim")
    async def claim(data: ReceiverInput, request: Request) -> dict[str, object]:
        readiness = await ready(data, request)
        task = await tasks.claim(
            data.binding_id, data.lease_id, secret(request), readiness, data.service_instance_id
        )
        return {
            "claim": {"request_id": task.receipt.request_id, "claim_id": task.claim_id}
            if task
            else None
        }

    @app.post("/v1/messaging/receiver/tasks/{request_id}/permit")
    async def permit(request_id: str, data: ClaimInput, request: Request) -> dict[str, object]:
        readiness = await ready(data, request)
        task = await tasks.ledger.get(request_id)
        if data.binding_id != task.binding.binding_id:
            raise HubError(ErrorCode.AUTHENTICATION)
        ticket = await tasks.permit(
            request_id,
            data.claim_id,
            data.lease_id,
            secret(request),
            readiness,
            data.service_instance_id,
        )
        return {"ticket": asdict(ticket) if ticket else None}

    @app.post("/v1/messaging/receiver/tasks/{request_id}/result")
    async def result(request_id: str, data: ResultInput, request: Request) -> dict[str, object]:
        mcp_authorize(request)
        lease_secret = secret(request)
        current = await verifier.receiver(
            client_port(request),
            data.boot_id,
            data.desktop_id,
            data.native_id,
            data.registry_version,
            tasks.peers.clock.now(),
        )
        task = await tasks.ledger.get(request_id)
        if data.binding_id != task.binding.binding_id:
            raise HubError(ErrorCode.AUTHENTICATION)
        return asdict(
            await tasks.report(
                request_id,
                data.claim_id,
                data.lease_id,
                lease_secret,
                current,
                data.service_instance_id,
                WorkerResult(data.state, data.reason),
            )
        )
