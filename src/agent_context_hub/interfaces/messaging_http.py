"""B enrollment API. Decisions require the existing browser-only authorization."""

from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated, Literal, Protocol

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_context_hub.application.messaging_peers import MessagingPeers
from agent_context_hub.domain.errors import ErrorCode, HubError
from agent_context_hub.domain.messaging import CodexCaller
from agent_context_hub.domain.messaging_peers import ReceiverSnapshot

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


def messaging_routes(
    app: FastAPI,
    peers: MessagingPeers,
    verifier: PeerVerifier,
    authorize: Callable[[Request], None],
    panel_authorize: Callable[[Request], None],
    mcp_authorize: Callable[[Request], None],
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
            "dispatch_available": False,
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
            "dispatch_available": False,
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
            "dispatch_available": False,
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
